"""Per-conversation tool IDs on the native Responses request path."""

from __future__ import annotations

import asyncio
import hashlib
import io
import json
import logging
import time
from collections import defaultdict
from contextlib import AsyncExitStack, asynccontextmanager
from copy import deepcopy
from functools import wraps
from uuid import uuid4

import anyio
import httpx
import zstandard
from starlette.responses import Response, StreamingResponse

from .errors import NexusError
from .network import REVERSE_PORT
from .tool_call_prompts import MODE_RULES, PROMPT_VERSION, READ_ORIGINAL_TOOL
from .tool_call_protocol import (
    format_tool_output,
    locate_spans,
    render_ranges,
    text_body,
    text_projection_supported,
    text_tokens,
)
from .upstream import UpstreamHTTPClient, upstream_error

logger = logging.getLogger(__name__)
CALLS = {"function_call", "custom_tool_call"}
OUTPUTS = {"function_call_output", "custom_tool_call_output"}
BLOB_PREFIX = "__nexus_blob__:"
BLOB_MIN_BYTES = 4096


def encode(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def externalize_tool_media(item: dict) -> tuple[dict, list[tuple[str, str]]]:
    """Replace large inline media URLs in a tool output with content-addressed blob refs."""
    output = item.get("output")
    if not isinstance(output, list):
        return item, []
    blobs: list[tuple[str, str]] = []
    changed = False
    new_output = []
    for block in output:
        if not isinstance(block, dict):
            new_output.append(block)
            continue
        updated = None
        for key in ("image_url", "audio_url"):
            value = block.get(key)
            if (
                isinstance(value, str)
                and len(value) >= BLOB_MIN_BYTES
                and not value.startswith(BLOB_PREFIX)
            ):
                digest = hashlib.sha256(value.encode("utf-8")).hexdigest()[:32]
                blobs.append((digest, value))
                updated = {**(updated or block), key: f"{BLOB_PREFIX}{digest}"}
        if updated is not None:
            changed = True
            new_output.append(updated)
        else:
            new_output.append(block)
    if not changed:
        return item, []
    return {**item, "output": new_output}, blobs


def _materialize_tool_media(item: dict, lookup) -> dict:
    output = item.get("output")
    if not isinstance(output, list):
        return item
    changed = False
    new_output = []
    for block in output:
        if not isinstance(block, dict):
            new_output.append(block)
            continue
        updated = None
        for key in ("image_url", "audio_url"):
            value = block.get(key)
            if isinstance(value, str) and value.startswith(BLOB_PREFIX):
                digest = value.removeprefix(BLOB_PREFIX)
                body = lookup(digest)
                if body is not None:
                    updated = {**(updated or block), key: body}
        if updated is not None:
            changed = True
            new_output.append(updated)
        else:
            new_output.append(block)
    if not changed:
        return item
    return {**item, "output": new_output}


def is_tool_output(item):
    # Native goal_objective outputs have no corresponding tool call.
    return item.get("type") in OUTPUTS and "call_id" in item


def is_passthrough_meta(meta: dict | str | None) -> bool:
    if isinstance(meta, str):
        try:
            meta = json.loads(meta)
        except ValueError:
            return False
    return isinstance(meta, dict) and meta.get("mode") == "passthrough"


def extract_request_meta(payload, headers=None) -> tuple[str | None, str | None, str | None, bool]:
    metadata = payload.get("client_metadata") if isinstance(payload, dict) else None
    metadata = metadata if isinstance(metadata, dict) else {}
    hdrs = {k.lower(): v for k, v in (headers or {}).items()}
    raw_turn_meta = metadata.get("x-codex-turn-metadata") or hdrs.get("x-codex-turn-metadata")
    turn_meta = {}
    if isinstance(raw_turn_meta, str):
        try:
            parsed = json.loads(raw_turn_meta)
            if isinstance(parsed, dict):
                turn_meta = parsed
        except ValueError:
            pass
    elif isinstance(raw_turn_meta, dict):
        turn_meta = raw_turn_meta
    thread = (
        metadata.get("thread_id")
        or metadata.get("session_id")
        or turn_meta.get("thread_id")
        or turn_meta.get("session_id")
        or hdrs.get("session_id")
        or (payload.get("prompt_cache_key") if isinstance(payload, dict) else None)
    )
    turn_id = metadata.get("turn_id") or turn_meta.get("turn_id") or None
    agent_name = turn_meta.get("agent_name")
    is_subagent_hdr = bool(
        hdrs.get("x-codex-parent-thread-id")
        or hdrs.get("x-openai-subagent")
        or (isinstance(agent_name, str) and agent_name and agent_name != "/root")
    )
    return thread, turn_id, agent_name, is_subagent_hdr


def transaction(function):
    @wraps(function)
    def call(self, *args, **kwargs):
        with self.lock, self.db:
            return function(self, *args, **kwargs)

    return call


class UpstreamStreamingResponse(StreamingResponse):
    def __init__(self, *args, cleanup, **kwargs):
        super().__init__(*args, **kwargs)
        self.cleanup = cleanup

    async def __call__(self, scope, receive, send):
        try:
            await super().__call__(scope, receive, send)
        finally:
            with anyio.CancelScope(shield=True):
                await self.cleanup.aclose()


class ToolContext:
    def __init__(self, service):
        self.service = service
        self.database = service.database
        self.db, self.lock = service.database.connection, service.database.lock
        self.http = UpstreamHTTPClient()
        self.serving_locks = defaultdict(asyncio.Lock)
        self.response_sockets = {}
        with self.lock, self.db:
            self.db.executescript("""
                CREATE TABLE IF NOT EXISTS tool_context_threads (
                    token TEXT PRIMARY KEY, machine TEXT NOT NULL, thread TEXT,
                    parent TEXT, compact INTEGER NOT NULL, counter INTEGER NOT NULL DEFAULT 0,
                    initialized INTEGER NOT NULL DEFAULT 0, rebase INTEGER NOT NULL DEFAULT 0,
                    meta TEXT NOT NULL, UNIQUE(machine,thread)
                );
                CREATE TABLE IF NOT EXISTS tool_context_calls (
                    token TEXT NOT NULL, call_id TEXT NOT NULL, ordinal INTEGER NOT NULL,
                    item TEXT NOT NULL, original TEXT, projected TEXT, turn_id TEXT,
                    refetch INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(token,call_id)
                );
                CREATE TABLE IF NOT EXISTS tool_context_blobs (
                    hash TEXT PRIMARY KEY, body TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS tool_context_ordinal ON tool_context_calls(token,ordinal);
                CREATE INDEX IF NOT EXISTS tool_context_pending
                    ON tool_context_calls(token,call_id) WHERE original IS NULL;
                CREATE TABLE IF NOT EXISTS tool_context_marks (
                    token TEXT NOT NULL, item_id TEXT NOT NULL, ordinal INTEGER NOT NULL,
                    PRIMARY KEY(token,item_id)
                );
                CREATE TABLE IF NOT EXISTS tool_context_compactions (
                    id TEXT PRIMARY KEY, machine TEXT NOT NULL, thread TEXT NOT NULL,
                    turn_id TEXT NOT NULL, before_item TEXT, item TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS tool_context_reads (
                    id INTEGER PRIMARY KEY, token TEXT NOT NULL, turn_id TEXT, event TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS tool_context_compactions_thread
                    ON tool_context_compactions(machine,thread,turn_id);
                CREATE INDEX IF NOT EXISTS tool_context_reads_turn
                    ON tool_context_reads(token,turn_id);
                CREATE TABLE IF NOT EXISTS upstream_requests (
                    id INTEGER PRIMARY KEY, started_at REAL NOT NULL,
                    machine TEXT NOT NULL, thread TEXT, turn_id TEXT,
                    kind TEXT NOT NULL, model TEXT,
                    body_bytes INTEGER NOT NULL, encoded_bytes INTEGER NOT NULL,
                    content_encoding TEXT, status_code INTEGER, error TEXT
                );
                CREATE INDEX IF NOT EXISTS upstream_requests_started ON upstream_requests(started_at);
            """)
            columns = {row[1] for row in self.db.execute("PRAGMA table_info(upstream_requests)")}
            for column in ("ended_at", "duration_ms"):
                if column not in columns:
                    self.db.execute(f"ALTER TABLE upstream_requests ADD COLUMN {column} REAL")
            self._known_threads = {
                (row["machine"], row["thread"])
                for row in self.db.execute(
                    "SELECT machine, thread FROM tool_context_threads WHERE thread IS NOT NULL"
                )
            }
            self._known_blobs = {
                row[0] for row in self.db.execute("SELECT hash FROM tool_context_blobs")
            }

    def _encode_original(self, item: dict) -> tuple[str, list[tuple[str, str]]]:
        compact, blobs = externalize_tool_media(item)
        return encode(compact), blobs

    def _decode_original(self, raw: str, conn=None) -> dict:
        item = json.loads(raw)
        if BLOB_PREFIX not in raw:
            return item
        db = conn or self.db
        cache: dict[str, str | None] = {}

        def lookup(digest: str) -> str | None:
            if digest not in cache:
                row = db.execute(
                    "SELECT body FROM tool_context_blobs WHERE hash=?", (digest,)
                ).fetchone()
                cache[digest] = row["body"] if row else None
            return cache[digest]

        return _materialize_tool_media(item, lookup)

    def _projected_item(self, row, conn=None) -> dict | None:
        if row["projected"]:
            return self._decode_original(row["projected"], conn)
        if row["original"]:
            return format_tool_output(
                self._decode_original(row["original"], conn), f"r{row['ordinal']}"
            )
        return None

    async def close(self):
        await asyncio.gather(*(socket.close() for socket in self.response_sockets.values()))
        self.response_sockets.clear()
        await self.http.aclose()

    def features(self):
        return {"toolCallId": self.service.store.data.get("features", {}).get("toolCallId", False)}

    async def update_features(self, values):
        if set(values) != {"toolCallId"} or type(values["toolCallId"]) is not bool:
            raise NexusError("工具调用编号必须是开关值")
        self.service.store.data["features"] = {
            **self.service.store.data.get("features", {}),
            **values,
        }
        await asyncio.to_thread(self.service.store.save)
        await self.service.events.publish(
            "", "nexus/features/updated", {"features": self.features()}
        )
        return self.features()

    def has_thread(self, machine, thread):
        return (machine, thread) in self._known_threads

    def has_proxy(self, machine, thread):
        if not thread:
            return False
        if (machine, thread) in self._known_threads:
            return True
        agent_limits = getattr(self.service, "agent_limits", None)
        if agent_limits is not None:
            root = agent_limits.key(machine, thread)[1]
            if root != thread and (machine, root) in self._known_threads:
                return True
        return False

    def thread(self, machine, thread):
        if thread is None or (machine, thread) not in self._known_threads:
            return None
        with self.database.reader() as conn:
            row = conn.execute(
                "SELECT * FROM tool_context_threads WHERE machine=? AND thread=?", (machine, thread)
            ).fetchone()
        return dict(row) if row else None

    def by_token(self, token):
        with self.database.reader() as conn:
            row = conn.execute(
                "SELECT * FROM tool_context_threads WHERE token=?", (token,)
            ).fetchone()
        if not row:
            raise NexusError("找不到工具调用记录", status_code=404)
        return dict(row)

    def settings(self, machine, thread):
        state = self.thread(machine, thread)
        return {"toolCallId": bool(state and not is_passthrough_meta(state.get("meta")))}

    def create(self, machine, meta, parent=None, thread=None):
        token = uuid4().hex
        with self.lock, self.db:
            self.db.execute(
                "INSERT INTO tool_context_threads(token,machine,thread,parent,compact,meta) VALUES (?,?,?,?,0,?)",
                (token, machine, thread, parent, encode(meta)),
            )
            if thread is not None:
                self._known_threads.add((machine, thread))
        return self.by_token(token)

    def bind(self, token, thread):
        with self.lock, self.db:
            row = self.db.execute(
                "UPDATE tool_context_threads SET thread=? WHERE token=? RETURNING machine",
                (thread, token),
            ).fetchone()
            if row and thread is not None:
                self._known_threads.add((row["machine"], thread))

    def discard(self, token):
        with self.lock, self.db:
            self.db.execute(
                "DELETE FROM tool_context_threads WHERE token=? AND thread IS NULL", (token,)
            )

    async def default_upstream(self, machine_id):
        account = (
            {"type": "chatgpt"}
            if self.service.demo
            else (await self.service.rpc(machine_id, "account/read", {})).get("account") or {}
        )
        return (
            "https://chatgpt.com/backend-api/codex"
            if account.get("type") == "chatgpt"
            else "https://api.openai.com/v1"
        )

    async def ensure_passthrough(self, machine_id, thread_id, config_overrides=None):
        if self.service.demo or self.has_proxy(machine_id, thread_id):
            return
        detail = self.service.sessions.thread_details.get((machine_id, thread_id)) or {}
        cwd = detail.get("cwd")
        config = (await self.service.rpc(machine_id, "config/read", {"cwd": cwd} if cwd else {}))[
            "config"
        ]
        effective = {**config, **(config_overrides or {})}
        origin_id = detail.get("modelProvider") or effective.get("model_provider") or "openai"
        provider = deepcopy((effective.get("model_providers") or {}).get(origin_id, {}))
        if provider.get("wire_api", "responses") != "responses" or provider.get("aws"):
            return
        upstream = provider.get("base_url")
        if origin_id == "openai":
            upstream = effective.get("openai_base_url") or upstream
        if not upstream:
            upstream = await self.default_upstream(machine_id)
        meta = {"upstream": upstream, "originProvider": origin_id, "mode": "passthrough"}
        await self.database.run(self.create, machine_id, meta, None, thread_id)

    async def configure(self, machine_id, method, params):
        if method not in {"thread/start", "thread/fork", "thread/resume"}:
            return params, None
        source = await self.database.run(self.thread, machine_id, params.get("threadId"))
        if method == "thread/start":
            if params.get("ephemeral"):
                return params, None
            tool_call_id = bool(self.features()["toolCallId"])
            if self.service.demo and not tool_call_id:
                return params, None
            config = (
                {}
                if self.service.demo
                else (
                    await self.service.rpc(
                        machine_id,
                        "config/read",
                        {"cwd": params["cwd"]} if params.get("cwd") else {},
                    )
                )["config"]
            )
            effective = {**config, **(params.get("config") or {})}
            origin_id = params.get("modelProvider") or effective.get("model_provider") or "openai"
            provider = deepcopy((effective.get("model_providers") or {}).get(origin_id, {}))
            if provider.get("wire_api", "responses") != "responses" or provider.get("aws"):
                if tool_call_id:
                    raise NexusError("工具调用编号需要 Responses 模型接口")
                return params, None
            upstream = provider.get("base_url")
            if origin_id == "openai":
                upstream = effective.get("openai_base_url") or upstream
            if not upstream:
                upstream = await self.default_upstream(machine_id)
            if tool_call_id:
                instructions = params.get("developerInstructions")
                if instructions is None:
                    instructions = effective.get("developer_instructions") or ""
                meta = {
                    "upstream": upstream,
                    "originProvider": origin_id,
                    "instructions": MODE_RULES + ("\n\n" + instructions if instructions else ""),
                    "promptVersion": PROMPT_VERSION,
                }
            else:
                meta = {
                    "upstream": upstream,
                    "originProvider": origin_id,
                    "mode": "passthrough",
                }
            state = await self.database.run(self.create, machine_id, meta)
        elif method == "thread/fork":
            if not source:
                return params, None
            state = await self.database.run(
                self.create, machine_id, json.loads(source["meta"]), parent=source["token"]
            )
        else:
            if not source:
                return params, None
            state = source
        created_token = state["token"] if method != "thread/resume" else None
        return self.params(state, params, method), created_token

    def params(self, state, params, method):
        meta = json.loads(state["meta"])
        passthrough = is_passthrough_meta(meta)
        machine = self.service.machine(state["machine"])
        base = (
            f"http://127.0.0.1:{REVERSE_PORT}"
            if machine.get("transport") == "ssh"
            else self.service.nexus_url
        )
        proxy_base = f"{base}/api/tool-context/{state['token']}/backend-api/codex"
        config = dict(params.get("config") or {})
        provider_id = meta["originProvider"]
        if provider_id == "openai":
            config["openai_base_url"] = proxy_base
        else:
            config[f"model_providers.{provider_id}.base_url"] = proxy_base
            config[f"model_providers.{provider_id}.supports_websockets"] = True
        result = {
            **params,
            "modelProvider": provider_id,
            "config": config,
        }
        if not passthrough:
            result["developerInstructions"] = meta["instructions"]
            if method == "thread/start":
                tools = list(params.get("dynamicTools") or [])
                tool = deepcopy(READ_ORIGINAL_TOOL)
                if tools and any("type" not in entry for entry in tools):
                    tool.pop("type")
                tools.append(tool)
                result["dynamicTools"] = tools
        return result

    def find_call(self, token, call_id):
        with self.database.reader() as conn:
            row = conn.execute(
                "SELECT * FROM tool_context_calls WHERE token=? AND call_id=?", (token, call_id)
            ).fetchone()
        return dict(row) if row else None

    def _load_calls(self, token, call_ids):
        calls = {}
        ids = list(call_ids)
        for start in range(0, len(ids), 500):
            chunk = ids[start : start + 500]
            placeholders = ",".join("?" for _ in chunk)
            for row in self.db.execute(
                f"SELECT * FROM tool_context_calls WHERE token=? AND call_id IN ({placeholders})",
                (token, *chunk),
            ):
                calls[row["call_id"]] = dict(row)
        return calls

    def ancestor_call(self, state, call_id):
        parent = state["parent"]
        while parent:
            if row := self.find_call(parent, call_id):
                return row
            parent = self.by_token(parent)["parent"]
        return None

    @transaction
    def register_call(self, state, item, turn_id):
        encoded = encode(item)
        if row := self.find_call(state["token"], item["call_id"]):
            if row["item"] != encoded:
                self.db.execute(
                    "UPDATE tool_context_calls SET item=? WHERE token=? AND call_id=?",
                    (encoded, state["token"], item["call_id"]),
                )
                row["item"] = encoded
            return row
        self.db.execute(
            "UPDATE tool_context_threads SET counter=counter+1 WHERE token=?", (state["token"],)
        )
        number = self.db.execute(
            "SELECT counter FROM tool_context_threads WHERE token=?", (state["token"],)
        ).fetchone()[0]
        self.db.execute(
            "INSERT INTO tool_context_calls(token,call_id,ordinal,item,turn_id) VALUES (?,?,?,?,?)",
            (state["token"], item["call_id"], number, encoded, turn_id),
        )
        return {
            "token": state["token"],
            "call_id": item["call_id"],
            "ordinal": number,
            "item": encoded,
            "original": None,
            "projected": None,
            "turn_id": turn_id,
            "refetch": 0,
        }

    @transaction
    def initialize_history(self, state, items):
        if state["initialized"] and not state["rebase"]:
            return
        token = state["token"]
        visible_ids = {
            item["call_id"] for item in items if item.get("type") in CALLS or is_tool_output(item)
        }
        known = self._load_calls(token, visible_ids) if visible_ids else {}
        missing = visible_ids - known.keys()
        if missing and state["parent"]:
            inherited_rows = []
            parent = state["parent"]
            while parent and missing:
                found = self._load_calls(parent, missing)
                for call_id, row in found.items():
                    inherited_rows.append(
                        (
                            token,
                            row["call_id"],
                            row["ordinal"],
                            row["item"],
                            row["original"],
                            row["projected"],
                            row["turn_id"],
                            row["refetch"],
                        )
                    )
                    known[call_id] = {**row, "token": token}
                missing -= found.keys()
                if missing:
                    parent = self.by_token(parent)["parent"]
            if inherited_rows:
                self.db.executemany(
                    "INSERT OR IGNORE INTO tool_context_calls VALUES (?,?,?,?,?,?,?,?)",
                    inherited_rows,
                )
        boundary = max((r["ordinal"] for r in known.values()), default=0)
        mark_keys = list(
            {key for item in items if (key := item.get("encrypted_content") or item.get("id"))}
        )
        parent = token if state["rebase"] else state["parent"]
        while parent and mark_keys:
            for start in range(0, len(mark_keys), 500):
                chunk = mark_keys[start : start + 500]
                placeholders = ",".join("?" for _ in chunk)
                row = self.db.execute(
                    f"SELECT max(ordinal) FROM tool_context_marks WHERE token=? AND item_id IN ({placeholders})",
                    (parent, *chunk),
                ).fetchone()
                if row and row[0] is not None:
                    boundary = max(boundary, row[0])
            parent = self.by_token(parent)["parent"]
        if state["parent"] and boundary:
            self.db.execute(
                "INSERT OR IGNORE INTO tool_context_calls SELECT ?,call_id,ordinal,item,original,projected,turn_id,refetch FROM tool_context_calls WHERE token=? AND ordinal<=?",
                (token, state["parent"], boundary),
            )
        if state["rebase"]:
            self.db.execute(
                "DELETE FROM tool_context_calls WHERE token=? AND ordinal>?", (token, boundary)
            )
        self.db.execute(
            "UPDATE tool_context_threads SET counter=?,initialized=1,rebase=0 WHERE token=?",
            (boundary, token),
        )

    def apply_subagent_settings(
        self, state, payload, *, route=None, headers=None, rewrite_settings=True
    ):
        if not rewrite_settings or not isinstance(payload, dict):
            return payload
        agent_limits = getattr(self.service, "agent_limits", None)
        if agent_limits is None:
            return payload
        _, _, agent_name, is_sub_hdr = extract_request_meta(payload, headers)
        root_id = route["thread"] if route else None
        thread_id = state.get("thread")
        is_sub = (
            is_sub_hdr
            or bool(state.get("parent"))
            or bool(root_id and thread_id and thread_id != root_id)
            or bool(thread_id and agent_limits.key(state["machine"], thread_id)[1] != thread_id)
        )
        if not is_sub:
            return payload
        settings = agent_limits.resolve_subagent_settings(
            state["machine"],
            thread_id,
            root_thread_id=root_id,
            agent_name=agent_name,
            persist=True,
        )
        if not settings:
            return payload
        updated = dict(payload)
        if "model" in settings:
            updated["model"] = settings["model"]
        if "reasoningEffort" in settings:
            updated["reasoning"] = {
                **(payload.get("reasoning") or {}),
                "effort": settings["reasoningEffort"],
            }
        tier = settings["serviceTier"]
        if tier == "default":
            updated.pop("service_tier", None)
        else:
            updated["service_tier"] = tier
        return updated

    def prepare_input(self, state, payload, turn_id):
        if is_passthrough_meta(state.get("meta")):
            return payload
        return self._prepare_tool_context_input(state, payload, turn_id)

    def prepare_payload(
        self, state, payload, turn_id, *, route=None, headers=None, rewrite_settings=True
    ):
        prepared = self.prepare_input(state, payload, turn_id)
        return self.apply_subagent_settings(
            state,
            prepared,
            route=route,
            headers=headers,
            rewrite_settings=rewrite_settings,
        )

    @transaction
    def _prepare_tool_context_input(self, state, payload, turn_id):
        token = state["token"]
        items = list(payload.get("input", []))
        if not state["initialized"] or state["rebase"]:
            self.initialize_history(state, items)
        visible_calls = {i["call_id"] for i in items if i.get("type") in CALLS or is_tool_output(i)}
        pending = self.db.execute(
            "SELECT call_id FROM tool_context_calls WHERE token=? AND original IS NULL",
            (token,),
        ).fetchall()
        folded = any(i.get("type") == "compaction" for i in items)
        abandoned = [r[0] for r in pending if r[0] not in visible_calls] if not folded else []
        if abandoned:
            self.db.executemany(
                "DELETE FROM tool_context_calls WHERE token=? AND call_id=?",
                [(token, call_id) for call_id in abandoned],
            )
            self.db.execute(
                "UPDATE tool_context_threads SET counter=(SELECT coalesce(max(ordinal),0) FROM tool_context_calls WHERE token=?) WHERE token=?",
                (token, token),
            )
        calls_by_id = self._load_calls(token, visible_calls) if visible_calls else {}
        counter = self.db.execute(
            "SELECT counter FROM tool_context_threads WHERE token=?", (token,)
        ).fetchone()[0]
        initial_counter = counter
        new_calls = []
        item_updates = []
        refetch_ids = set()
        read_receipt = None
        for item in items:
            if item.get("type") not in CALLS:
                continue
            call_id = item["call_id"]
            encoded = encode(item)
            row = calls_by_id.get(call_id)
            if row is not None:
                if row["item"] != encoded:
                    item_updates.append((encoded, token, call_id))
                    row["item"] = encoded
            else:
                counter += 1
                row = {
                    "token": token,
                    "call_id": call_id,
                    "ordinal": counter,
                    "item": encoded,
                    "original": None,
                    "projected": None,
                    "turn_id": turn_id,
                    "refetch": 0,
                }
                calls_by_id[call_id] = row
                new_calls.append((token, call_id, counter, encoded, turn_id))
            code = item.get("input") or item.get("arguments") or ""
            if item.get("name") == "read_original" or "read_original" in code:
                if read_receipt is None:
                    read_receipt = bool(
                        self.db.execute(
                            "SELECT 1 FROM tool_context_reads WHERE token=? AND turn_id=? LIMIT 1",
                            (token, turn_id),
                        ).fetchone()
                    )
                if read_receipt and not row["refetch"]:
                    row["refetch"] = 1
                    refetch_ids.add(call_id)
        if counter != initial_counter:
            self.db.execute(
                "UPDATE tool_context_threads SET counter=? WHERE token=?", (counter, token)
            )
        if new_calls:
            self.db.executemany(
                "INSERT INTO tool_context_calls(token,call_id,ordinal,item,turn_id) VALUES (?,?,?,?,?)",
                new_calls,
            )
        if item_updates:
            self.db.executemany(
                "UPDATE tool_context_calls SET item=? WHERE token=? AND call_id=?",
                item_updates,
            )
        if refetch_ids:
            self.db.executemany(
                "UPDATE tool_context_calls SET refetch=1 WHERE token=? AND call_id=?",
                [(token, call_id) for call_id in refetch_ids],
            )
        output_updates = []
        blob_updates: dict[str, str] = {}
        for index, item in enumerate(items):
            if not is_tool_output(item):
                continue
            row = calls_by_id.get(item["call_id"])
            if not row:
                continue
            sid = f"r{row['ordinal']}"
            if row["original"] is None:
                marked = format_tool_output(item, sid)
                orig_enc, blobs = self._encode_original(item)
                for digest, body in blobs:
                    if digest not in self._known_blobs:
                        blob_updates[digest] = body
                row["original"] = orig_enc
                row["projected"] = None
                output_updates.append((orig_enc, None, token, item["call_id"]))
                items[index] = marked
            else:
                items[index] = self._projected_item(row, self.db)
        if blob_updates:
            self.db.executemany(
                "INSERT OR IGNORE INTO tool_context_blobs(hash, body) VALUES (?, ?)",
                list(blob_updates.items()),
            )
            self._known_blobs.update(blob_updates)
        if output_updates:
            self.db.executemany(
                "UPDATE tool_context_calls SET original=?,projected=? WHERE token=? AND call_id=?",
                output_updates,
            )
        first_call = next(
            (calls_by_id.get(i["call_id"]) for i in items if i.get("type") in CALLS),
            None,
        )
        offset = first_call["ordinal"] - 1 if first_call else counter
        if offset:
            checkpoint = {
                "type": "message",
                "role": "developer",
                "content": [
                    {
                        "type": "input_text",
                        "text": f"Tool-call sequence offset: {offset}. Add this offset when numbering the retained top-level function and custom calls below.",
                    }
                ],
            }
            position = 0
            while position < len(items) and (
                items[position].get("type") == "additional_tools"
                or items[position].get("role") == "developer"
            ):
                position += 1
            items.insert(position, checkpoint)
        return {**payload, "input": items}

    async def read_original(self, machine, params):
        return await self.database.run(self._read_original, machine, params)

    @transaction
    def _read_original(self, machine, params):
        state = self.thread(machine, params["threadId"])
        arguments = params["arguments"]
        sid = arguments["source_id"]
        number = int(sid.removeprefix("r"))
        with self.lock:
            row = self.db.execute(
                "SELECT * FROM tool_context_calls WHERE token=? AND ordinal=? AND original IS NOT NULL ORDER BY rowid DESC LIMIT 1",
                (state["token"], number),
            ).fetchone()
        if not row:
            raise NexusError("找不到这条工具返回的原文")
        original = self._decode_original(row["original"], self.db)
        raw = text_body(original)
        whole = all(arguments.get(key) is None for key in ("start", "end")) and not arguments.get(
            "anchors"
        )
        if whole and not text_projection_supported(original):
            content = []
            for block in original["output"]:
                if block["type"] == "input_text":
                    content.append({"type": "inputText", "text": block["text"]})
                elif block["type"] == "input_image":
                    content.append({"type": "inputImage", "imageUrl": block["image_url"]})
                elif block["type"] == "input_audio":
                    content.append({"type": "inputAudio", "audioUrl": block["audio_url"]})
        else:
            content = None
        anchors = arguments.get("anchors") or None
        diagnostic = None
        if anchors:
            ranges, diagnostic = locate_spans(raw, anchors)
        else:
            start, end = arguments.get("start", 0), arguments.get("end", len(raw))
            if (
                type(start) is not int
                or type(end) is not int
                or not 0 <= start <= len(raw)
                or end < start
            ):
                ranges, diagnostic = [], {"type": "invalid_range"}
            else:
                ranges = [{"start": start, "end": min(end, len(raw))}]
        if diagnostic:
            ranges = [{"start": 0, "end": len(raw)}]
        text = render_ranges(raw, ranges)
        with self.lock, self.db:
            # Code-mode callbacks can have a nested ID; preserve all pending outputs in that batch.
            self.db.execute(
                "UPDATE tool_context_calls SET refetch=1 WHERE token=? AND turn_id=?",
                (state["token"], params.get("turnId")),
            )
            event = {
                "source_id": sid,
                "call_id": params["callId"],
                "ranges": ranges,
                "content": text,
                "text_tokens": text_tokens(text),
                "diagnostic": diagnostic,
            }
            self.db.execute(
                "INSERT INTO tool_context_reads(token,turn_id,event) VALUES (?,?,?)",
                (state["token"], params.get("turnId"), encode(event)),
            )
        return {
            "contentItems": content
            if content is not None
            else [{"type": "inputText", "text": text}],
            "success": True,
        }

    def native_event(self, machine, method, params):
        if method != "thread/reverted":
            return
        thread = params.get("threadId") or params.get("thread", {}).get("id")
        if not self.thread(machine, thread):
            return
        with self.lock, self.db:
            self.db.execute(
                "UPDATE tool_context_threads SET rebase=1 WHERE machine=? AND thread=?",
                (machine, thread),
            )

    def context_item(self, machine, thread, item):
        if is_tool_output(item) and (state := self.thread(machine, thread)):
            if (row := self.find_call(state["token"], item["call_id"])) and (
                row["projected"] or row["original"]
            ):
                with self.database.reader() as conn:
                    return self._projected_item(row, conn)
        return item

    def start_request(self, state, turn_id, kind, model, body_bytes, encoded_bytes, encoding):
        with self.lock, self.db:
            return self.db.execute(
                """INSERT INTO upstream_requests
                    (started_at,machine,thread,turn_id,kind,model,body_bytes,encoded_bytes,content_encoding)
                    VALUES (?,?,?,?,?,?,?,?,?)""",
                (
                    time.time(),
                    state["machine"],
                    state["thread"],
                    turn_id,
                    kind,
                    model,
                    body_bytes,
                    encoded_bytes,
                    encoding,
                ),
            ).lastrowid

    def finish_request(self, request_id, result, started):
        with self.lock, self.db:
            self.db.execute(
                "UPDATE upstream_requests SET status_code=?,error=?,ended_at=?,duration_ms=? WHERE id=?",
                (
                    result["status_code"],
                    result["error"],
                    time.time(),
                    (time.monotonic() - started) * 1000,
                    request_id,
                ),
            )

    @asynccontextmanager
    async def track_request(
        self, state, turn_id, kind, model, body_bytes, encoded_bytes, encoding=None
    ):
        started = time.monotonic()
        request_id = await self.database.run(
            self.start_request, state, turn_id, kind, model, body_bytes, encoded_bytes, encoding
        )
        result = {"status_code": None, "error": None}
        try:
            yield result
        except BaseException as error:
            result["error"] = result["error"] or type(error).__name__
            raise
        finally:
            await self.database.run(self.finish_request, request_id, result, started)

    @asynccontextmanager
    async def upstream_request(self, state, turn_id, kind, method, url, headers, body, model=None):
        body_bytes = len(body)
        if headers.get("content-encoding") == "zstd":
            body = zstandard.ZstdCompressor(level=3).compress(body)
        async with self.track_request(
            state, turn_id, kind, model, body_bytes, len(body), headers.get("content-encoding")
        ) as result:
            async with self.http.stream(method, url, headers=headers, content=body) as response:
                result["status_code"] = response.status_code
                yield response

    async def while_connected(self, request, operation):
        task = asyncio.ensure_future(operation)

        async def disconnected():
            while not await request.is_disconnected():
                await asyncio.sleep(0.1)

        watcher = asyncio.create_task(disconnected())
        try:
            done, _ = await asyncio.wait({task, watcher}, return_when=asyncio.FIRST_COMPLETED)
            if watcher in done:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
                return None
            return await task
        finally:
            for pending in (task, watcher):
                if not pending.done():
                    pending.cancel()
            await asyncio.gather(task, watcher, return_exceptions=True)

    async def upstream_changed(self, state, turn_id, error=None):
        key = (state["machine"], state["thread"])
        sessions = self.service.sessions
        if not turn_id or sessions.active_turns.get(key) != turn_id:
            return
        retrying = {"turnId": turn_id, **error} if error else None
        if sessions.retrying_turns.get(key) == retrying:
            return
        params = {"threadId": state["thread"], "turnId": turn_id, "error": error}
        sessions.apply(state["machine"], "nexus/upstream/changed", params)
        await self.service.events.publish(state["machine"], "nexus/upstream/changed", params)

    async def proxy_route(self, token, path, request):
        route = await self.database.run_read(self.by_token, token)
        meta = json.loads(route["meta"])
        if not meta.get("upstream"):
            meta["upstream"] = await self.default_upstream(route["machine"])
            await self.database.execute(
                "UPDATE tool_context_threads SET meta=? WHERE token=?", (encode(meta), token)
            )
        suffix = path.removeprefix("backend-api/codex").lstrip("/")
        url = meta["upstream"].rstrip("/") + "/" + suffix
        if request.url.query:
            url += "?" + request.url.query
        return route, meta, suffix, url

    def request_state(self, route, meta, payload, headers=None):
        route = self.by_token(route["token"])
        extracted_thread, extracted_turn, _, _ = extract_request_meta(payload, headers)
        thread = extracted_thread or route["thread"]
        turn_id = extracted_turn or self.service.sessions.active_turns.get(
            (route["machine"], thread)
        )
        state = route
        if route["thread"] is None:
            self.bind(route["token"], thread)
            state = self.by_token(route["token"])
        elif thread and thread != route["thread"]:
            state = self.thread(route["machine"], thread) or self.create(
                route["machine"], meta, parent=route["token"], thread=thread
            )
        return state, turn_id

    @transaction
    def observe_output(self, state, event, turn_id):
        if event["type"] not in {"response.output_item.added", "response.output_item.done"}:
            return
        item = event["item"]
        if item.get("type") in CALLS:
            self.register_call(state, item, turn_id)
        key = item.get("encrypted_content") or item.get("id")
        if (
            event["type"] == "response.output_item.done"
            and key
            and item.get("type") == "compaction"
        ):
            counter = self.by_token(state["token"])["counter"]
            with self.lock, self.db:
                self.db.execute(
                    "INSERT OR REPLACE INTO tool_context_marks VALUES (?,?,?)",
                    (state["token"], key, counter),
                )

    async def observe_event(self, state, event, turn_id):
        event_type = event["type"]
        if event_type == "response.created":
            sessions = getattr(self.service, "sessions", None)
            if sessions is not None and hasattr(sessions, "record_response_created"):
                sessions.record_response_created(state["machine"], state["thread"])
        elif event_type == "response.completed":
            sessions = getattr(self.service, "sessions", None)
            usage = (event.get("response") or {}).get("usage") or {}
            output_tokens = usage.get("output_tokens")
            if (
                sessions is not None
                and hasattr(sessions, "record_response_completed")
                and isinstance(output_tokens, int)
                and output_tokens > 0
            ):
                sessions.record_response_completed(state["machine"], state["thread"], output_tokens)
        elif event_type in {"response.output_item.added", "response.output_item.done"}:
            if not is_passthrough_meta(state.get("meta")):
                item = event["item"]
                item_type = item.get("type")
                if item_type in CALLS or (
                    event_type == "response.output_item.done"
                    and item_type == "compaction"
                    and (item.get("encrypted_content") or item.get("id"))
                ):
                    await self.database.run(self.observe_output, state, event, turn_id)
        elif event_type in {"error", "response.failed"}:
            payload = event.get("response") or event
            status = event.get("status", event.get("status_code"))
            await self.upstream_changed(state, turn_id, upstream_error(payload, status))

    @transaction
    def mark_compaction(self, state, items):
        counter = self.by_token(state["token"])["counter"]
        self.db.executemany(
            "INSERT OR REPLACE INTO tool_context_marks VALUES (?,?,?)",
            [
                (state["token"], key, counter)
                for item in items
                if (key := item.get("encrypted_content") or item.get("id"))
            ],
        )

    async def proxy(self, token, path, request):
        route, meta, suffix, url = await self.proxy_route(token, path, request)
        headers = {
            k: v
            for k, v in request.headers.items()
            if k.lower() not in {"host", "content-length", "connection", "accept-encoding"}
        }
        body = await request.body()
        if request.headers.get("content-encoding") == "zstd":
            with zstandard.ZstdDecompressor().stream_reader(io.BytesIO(body)) as reader:
                body = reader.read()
        payload = json.loads(body) if body else None
        state = route
        turn_id = None
        if payload is not None:
            state, turn_id = await self.database.run(
                self.request_state, route, meta, payload, request.headers
            )
        if (
            suffix == "responses"
            and request.method == "POST"
            and payload is not None
            and payload.get("stream") is True
        ):
            from .responses_socket import proxy_http

            response = await proxy_http(self, request, state, payload, url, turn_id, route=route)
            if response is not None:
                return response
        if payload is not None and suffix in {"responses", "responses/compact"}:
            async with self.serving_locks[state["token"]]:
                payload = await self.database.run(
                    lambda: self.prepare_payload(
                        state,
                        payload,
                        turn_id,
                        route=route,
                        headers=request.headers,
                        rewrite_settings=suffix == "responses",
                    )
                )
                records = self.service.context_records
                if hasattr(records, "enqueue_items"):
                    records.enqueue_items(state["machine"], payload["input"])
                else:
                    await self.database.run(
                        records.record_items, state["machine"], payload["input"]
                    )
                body = encode(payload).encode()
        if await request.is_disconnected():
            return Response(status_code=499)
        cleanup = AsyncExitStack()
        model_request = suffix in {"responses", "responses/compact"} and payload is not None
        try:
            upstream = await cleanup.enter_async_context(
                self.upstream_request(
                    state,
                    turn_id,
                    suffix,
                    request.method,
                    url,
                    headers,
                    body,
                    payload.get("model") if payload is not None else None,
                )
            )
        except httpx.RequestError as error:
            status = 504 if isinstance(error, httpx.TimeoutException) else 502
            if model_request:
                await self.upstream_changed(
                    state, turn_id, {"statusCode": status, "message": type(error).__name__}
                )
            raise NexusError(
                "上游连接失败（{0}）", status_code=status, values=(type(error).__name__,)
            ) from error
        if model_request and upstream.is_success:
            if model := payload.get("model"):
                await self.service.sessions.remember_model(
                    (state["machine"], state["thread"]), model
                )
            await self.upstream_changed(state, turn_id)
        response_headers = {
            k: v
            for k, v in upstream.headers.items()
            if k.lower()
            not in {"content-length", "content-encoding", "transfer-encoding", "connection"}
        }
        # The Codex upstream can omit Content-Type on SSE responses.
        streaming = (
            suffix == "responses" and payload is not None and payload.get("stream") is True
        ) or "text/event-stream" in upstream.headers.get("content-type", "")
        if upstream.status_code >= 400 or not streaming:
            try:
                content = await upstream.aread()
            finally:
                await cleanup.aclose()
            if model_request and upstream.is_error:
                try:
                    body = upstream.json()
                except ValueError:
                    body = {}
                await self.upstream_changed(
                    state,
                    turn_id,
                    upstream_error(body, upstream.status_code, upstream.reason_phrase),
                )
            if (
                upstream.status_code < 400
                and suffix == "responses/compact"
                and not is_passthrough_meta(state.get("meta"))
            ):
                compacted = json.loads(content)
                await self.database.run(self.mark_compaction, state, compacted.get("output", []))
            return Response(content, status_code=upstream.status_code, headers=response_headers)

        response_headers.setdefault("content-type", "text/event-stream")
        response_headers["x-accel-buffering"] = "no"

        async def stream():
            try:
                async for line in upstream.aiter_lines():
                    if line.startswith("data: ") and line[6:] != "[DONE]":
                        event = json.loads(line[6:])
                        await self.observe_event(state, event, turn_id)
                    yield (line + "\n").encode()
            except httpx.RequestError as error:
                status = 504 if isinstance(error, httpx.TimeoutException) else 502
                await self.upstream_changed(
                    state, turn_id, {"statusCode": status, "message": type(error).__name__}
                )
                raise
            finally:
                await cleanup.aclose()

        return UpstreamStreamingResponse(
            stream(), status_code=upstream.status_code, headers=response_headers, cleanup=cleanup
        )
