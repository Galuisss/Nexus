"""Antigravity sessions. The official CLI owns authentication, inference and history."""

import asyncio
import json
import logging
import mimetypes
import re
from collections import defaultdict, deque
from copy import deepcopy
from datetime import datetime
from time import monotonic, time
from uuid import uuid4

from .acp import ACP, catalog, cli, is_agy, model_parts
from .agy_transcript import Transcript
from .errors import NexusError
from .messaging import bot_id
from .network import REVERSE_PORT

logger = logging.getLogger(__name__)


class Antigravity:
    def __init__(self, service):
        self.service = service
        self.hosts = {}
        self.callers = {}
        service.database.connection.execute("""CREATE TABLE IF NOT EXISTS agy_sessions (
            machine_id TEXT, thread_id TEXT, metadata TEXT NOT NULL,
            PRIMARY KEY(machine_id, thread_id)
        )""")

    def host(self, machine_id):
        machine = self.service.machine(machine_id)
        if (
            self.service.demo
            or self.service.runtime.status.get(machine_id, {}).get("status") != "connected"
        ):
            raise NexusError("机器未连接", status_code=503)
        if machine_id not in self.hosts:
            self.hosts[machine_id] = AgyHost(self.service, machine)
        return self.hosts[machine_id]

    def discover(self, machine_id):
        if self.service.demo:
            return
        host = self.host(machine_id)
        if not host.discovery:
            host.discovery = asyncio.create_task(host.discover(), name="agy-discover")
        else:
            host.refresh.set()

    async def close(self, machine_id=None):
        if machine_id is None:
            await asyncio.gather(*(self.close(mid) for mid in list(self.hosts)))
        elif host := self.hosts.pop(machine_id, None):
            await host.close()


class AgyHost:
    def __init__(self, service, machine):
        self.service = service
        self.machine = machine
        self.mid = machine["id"]
        self.email = None
        self.plan = None
        self.discovery = None
        self.refresh = asyncio.Event()
        self.identified = asyncio.Event()
        self.ready = asyncio.Event()
        self.acp = None
        self.lock = asyncio.Lock()
        self.model_lock = asyncio.Lock()
        self.models = []
        self.expires = 0
        self.threads = {}
        self.locks = defaultdict(asyncio.Lock)
        self.permissions = {}
        self.closing = False

    async def close(self):
        self.closing = True
        if self.discovery:
            self.discovery.cancel()
            await asyncio.gather(self.discovery, return_exceptions=True)
        for thread in list(self.threads.values()):
            thread.clear_caller()
        if self.acp:
            await self.acp.close()
        await asyncio.gather(
            *(t.task for t in self.threads.values() if t.task), return_exceptions=True
        )

    async def discover(self):
        while True:
            self.refresh.clear()
            try:
                await self.identity()
                self.identified.set()
                if self.email:
                    await self.inventory()
            except NexusError as exc:
                if self.email:
                    logger.warning("Antigravity inventory %s: %s", self.mid, exc)
            except Exception:
                logger.exception("Antigravity discovery %s", self.mid)
            finally:
                self.identified.set()
                self.ready.set()
            try:
                await asyncio.wait_for(self.refresh.wait(), 300)
            except TimeoutError:
                pass

    async def identity(self):
        try:
            status = await cli(self.machine, "login", "--status")
        except NexusError:
            status = ""
        match = re.search(r"Signed in as (\S+)", status)
        email = match[1] if match else None
        if email != self.email:
            self.email = email
            self.plan = None
            self.models = []
            self.expires = 0
            await self.service._machine_event(self.mid)
        return email

    async def presets(self):
        await self.identified.wait()
        if not self.email:
            return []
        async with self.model_lock:
            if monotonic() >= self.expires:
                try:
                    self.models = catalog(await cli(self.machine, "models"))
                    self.expires = monotonic() + 300
                except NexusError:
                    self.expires = monotonic() + 30
            return self.models

    async def connection(self):
        async with self.lock:
            if self.closing:
                raise NexusError("机器未连接", status_code=503)
            if not self.acp or self.acp.reader.done():
                self.acp = await ACP.connect(self.machine, self.on_message)
            return self.acp

    def metadata(self):
        with self.service.database.reader() as db:
            return {
                row[0]: json.loads(row[1])
                for row in db.execute(
                    "SELECT thread_id,metadata FROM agy_sessions WHERE machine_id=?", (self.mid,)
                )
            }

    async def inventory(self):
        connection = await self.connection()
        entries = []
        params = {}
        while True:
            page = await connection.request("session/list", **params)
            entries.extend(page["sessions"])
            if not page.get("nextCursor"):
                break
            params["cursor"] = page["nextCursor"]
        saved = await self.service.database.run_read(self.metadata)
        summaries = []
        retained = {"agy:" + entry["sessionId"] for entry in entries}
        retained.update(t.tid for t in self.threads.values() if t.client or t.task)
        removed = await self.service.database.run(
            self.service.search_index.prune, self.mid, retained, agy=True
        )
        for tid in removed:
            self.threads.pop(tid, None)
            self.service.sessions.thread_details.pop((self.mid, tid), None)
        if removed:
            await self.service.search_sync._publish_threads(self.mid, [], removed)
        for entry in entries:
            if entry.get("cwd") not in self.machine.get("projects", []):
                continue
            tid = "agy:" + entry["sessionId"]
            if tid not in self.threads:
                self.threads[tid] = AgySession(self, tid, entry["cwd"], saved.get(tid, {}))
            thread = self.threads[tid]
            if thread.task:
                continue
            stamp = entry.get("updatedAt")
            updated = int(datetime.fromisoformat(stamp).timestamp()) if stamp else 0
            if (
                thread.native_time
                and updated > thread.native_time
                and thread.transcript
                and updated > thread.details["updatedAt"]
            ):
                thread.client = None
                await self.service.events.publish(
                    self.mid, "nexus/history/changed", {"threadId": tid}
                )
            thread.native_time = updated
            thread.details.update(
                name=thread.metadata.get("name") or entry.get("title"),
                updatedAt=updated,
                recencyAt=updated,
            )
            thread.details.setdefault("createdAt", updated)
            summaries.append(thread.summary())
        await self.publish(summaries)

    async def publish(self, summaries):
        if not summaries or self.closing:
            return
        service = self.service
        for summary in summaries:
            service.sessions.remember_thread(self.mid, summary)
        _, changed = await service.database.run(service.search_index.remember, self.mid, summaries)
        if changed:
            await service.search_sync._publish_threads(self.mid, changed)
            await service.events.publish(self.mid, "nexus/search/updated", {})

    async def get(self, tid, *, load=True):
        if tid not in self.threads:
            await self.ready.wait()
        if tid not in self.threads:
            raise NexusError("找不到这个会话", status_code=404)
        thread = self.threads[tid]
        if load:
            async with self.locks[tid]:
                await thread.load()
        return thread

    def options(self, cwd, token):
        url = (
            f"http://127.0.0.1:{REVERSE_PORT}"
            if self.machine.get("transport") == "ssh"
            else self.service.nexus_url
        )
        return {
            "cwd": cwd,
            "mcpServers": [
                {
                    "type": "http",
                    "name": "nexus",
                    "url": url.rstrip("/") + "/mcp",
                    "headers": [{"name": "X-Nexus-Session", "value": token}],
                }
            ],
        }

    async def create(self, params, source=None):
        connection = await self.connection()
        token = str(uuid4())
        cwd = params.get("cwd") or (source and source.details["cwd"])
        if not cwd:
            raise NexusError("请输入项目目录")
        options = self.options(cwd, token)
        if source:
            result = await connection.request("session/fork", sessionId=source.sid, **options)
        else:
            result = await connection.request("session/new", **options)
        tid = "agy:" + result["sessionId"]
        session = AgySession(self, tid, cwd, {})
        self.threads[tid] = session
        session.details["createdAt"] = int(time())
        session.transcript = Transcript()
        if source:
            session.transcript.turns = deepcopy(source.transcript.turns)
            session.metadata["turns"] = deepcopy(source.metadata.get("turns", {}))
            session.details["forkedFromId"] = source.tid
        session.bind(connection, token, result)
        try:
            settings = source.settings if source else params
            effort = (
                settings.get("effort")
                or settings.get("reasoningEffort")
                or (settings.get("config") or {}).get("model_reasoning_effort")
            )
            await session.configure({**settings, "effort": effort})
        except BaseException:
            await session.discard()
            raise
        await session.emit("thread/started", thread=session.summary())
        await session.persist()
        if source:
            await session.index_content()
        return {"thread": session.summary(), **session.settings}

    async def on_message(self, client, message):
        params = message.get("params", {})
        thread = self.threads.get("agy:" + params.get("sessionId", ""))
        if thread and message["method"] == "session/update":
            await thread.update(params["update"])
        elif thread and message["method"] == "session/request_permission":
            await thread.permission(client, message["id"], params)
        elif "id" in message:
            await client.write(
                id=message["id"], error={"code": -32601, "message": "Unsupported client method"}
            )

    async def respond(self, identifier, decision):
        client, request, choices = self.permissions.pop(identifier)
        option = choices.get(decision)
        outcome = (
            {"outcome": "selected", "optionId": option} if option else {"outcome": "cancelled"}
        )
        await client.write(id=request, result={"outcome": outcome})

    async def rpc(self, method, params):
        if method == "thread/start":
            return await self.create(params)
        tid = params["threadId"]
        thread = await self.get(tid, load=False)
        if method == "thread/read":
            return {"thread": thread.summary()}
        if method == "thread/name/set":
            return await thread.rename(params["name"])
        if method in ("thread/archive", "thread/unarchive"):
            return await thread.archive(method == "thread/archive")
        if method == "turn/interrupt":
            return await thread.interrupt(params.get("turnId"))
        if method == "thread/backgroundTerminals/list":
            return {"data": [], "nextCursor": None}
        if method == "thread/turns/list":
            await self.get(tid)
            return thread.page(params.get("cursor"), params.get("limit", 30))
        if method == "turn/start":
            return await self.service.send_message(self.mid, tid, params)
        raise NexusError("Antigravity 不支持此操作", status_code=409)


class AgySession:
    def __init__(self, host, tid, cwd, metadata):
        self.host = host
        self.service = host.service
        self.mid = host.mid
        self.tid = tid
        self.sid = tid.removeprefix("agy:")
        self.key = (self.mid, tid)
        self.metadata = metadata
        self.details = {
            "id": tid,
            "botId": bot_id(tid),
            "backend": "agy",
            "modelProvider": "google",
            "cwd": cwd,
            "source": "cli",
            "preview": "",
            "name": metadata.get("name"),
            "archived": metadata.get("archived", False),
            "updatedAt": int(time()),
            "status": {"type": "idle"},
        }
        self.native_time = None
        self.client = None
        self.token = None
        self.settings = {}
        self.transcript = None
        self.replaying = False
        self.queue = deque()
        self.task = None
        self.turn_id = None

    def summary(self):
        return {**self.details, "machineId": self.mid, "machineName": self.host.machine["name"]}

    def clear_caller(self):
        self.service.agy.callers.pop(self.token, None)

    def bind(self, client, token, result):
        self.clear_caller()
        self.client = client
        self.token = token
        self.service.agy.callers[token] = self.tid
        self.host.plan = result.get("_meta", {}).get("antigravity", {}).get("tier", {}).get("name")
        models = result["models"]
        self.choices = [entry["modelId"] for entry in models["availableModels"]]
        model, effort = model_parts(models["currentModelId"])
        self.settings = {
            "model": "agy:" + model,
            "reasoningEffort": effort,
            "serviceTier": None,
            "agyMode": result.get("modes", {}).get("currentModeId", "default"),
        }
        self.service.sessions.thread_settings[self.key] = self.settings.copy()
        self.service.sessions.observed_threads.add(self.key)

    async def load(self):
        client = await self.host.connection()
        if client is self.client:
            return
        self.transcript = Transcript()
        self.replaying = True
        token = str(uuid4())
        try:
            result = await client.request(
                "session/load", sessionId=self.sid, **self.host.options(self.details["cwd"], token)
            )
            self.transcript.finish_message()
        finally:
            self.replaying = False
        self.bind(client, token, result)
        if settings := self.metadata.get("settings"):
            try:
                await self.configure(settings)
            except NexusError as exc:
                logger.warning("Antigravity settings %s: %s", self.tid, exc)
        await self.index_content()

    async def configure(self, options):
        model = options.get("model") or self.settings["model"]
        if not is_agy(model):
            raise NexusError("请选择 Antigravity 模型")
        family, explicit_effort = model_parts(model.removeprefix("agy:"))
        model = f"agy:{family}"
        variants = [
            identifier for identifier in self.choices if model_parts(identifier)[0] == family
        ]
        if not variants:
            raise NexusError("模型不可用")
        effort = options.get("effort") or options.get("reasoningEffort") or explicit_effort
        if not effort and model == self.settings["model"]:
            effort = self.settings["reasoningEffort"]
        if not effort and model != self.settings["model"]:
            effort = self.service.store.session_defaults["models"].get(model, {}).get("effort")
        if not effort:
            effort = model_parts(variants[0])[1]
        native = family + (f"-{effort}" if effort else "")
        if native not in variants:
            raise NexusError("模型不支持该推理强度")
        if model != self.settings["model"] or effort != self.settings["reasoningEffort"]:
            await self.client.request("session/set_model", sessionId=self.sid, modelId=native)
            self.settings.update(model=model, reasoningEffort=effort)
        mode = options.get("agyMode")
        if mode and mode != self.settings["agyMode"]:
            await self.client.request("session/set_mode", sessionId=self.sid, modeId=mode)
            self.settings["agyMode"] = mode
        self.service.sessions.thread_settings[self.key] = self.settings.copy()

    async def change(self, settings, save_defaults):
        if settings.keys() - {"model", "effort", "reasoningEffort", "agyMode"}:
            raise NexusError("Antigravity 不支持此操作", status_code=409)
        async with self.service.turn_locks[self.key]:
            await self.configure(settings)
            self.service.remember_session_defaults(self.settings, save_defaults or [])
            await self.persist()
            await self.emit("thread/settings/updated", threadSettings=self.settings.copy())
            return {**self.state(), "appliesTo": "nextTurn"}

    def save(self, metadata):
        with self.service.database.connection as db:
            db.execute("INSERT OR REPLACE INTO agy_sessions VALUES(?,?,?)", (*self.key, metadata))

    async def persist(self):
        if self.settings:
            self.metadata["settings"] = self.settings.copy()
        await self.service.database.run(self.save, json.dumps(self.metadata))
        await self.host.publish([self.summary()])

    async def index_content(self):
        turns = self.transcript.turns
        entries = [
            {"turnId": turn["id"], "item": item}
            for turn in turns
            for item in turn["items"]
            if item["type"] in {"userMessage", "agentMessage"}
        ]
        index = self.service.search_index
        rowid, _, _ = await self.service.database.run_read(index.versions, *self.key)
        await self.service.database.run(
            index.replace_turns,
            rowid,
            turns,
            entries,
            {turn["id"] for turn in turns},
            str(self.details["updatedAt"]),
        )
        await self.service.events.publish(self.mid, "nexus/search/updated", {})

    async def emit(self, method, **params):
        await self.service._notification(self.mid, method, {"threadId": self.tid, **params})

    async def rename(self, name):
        self.metadata["name"] = self.details["name"] = name
        await self.persist()
        await self.emit("thread/name/updated", threadName=name)
        return {}

    async def archive(self, archived):
        if self.task:
            raise NexusError("请先停止当前任务", status_code=409)
        self.metadata["archived"] = self.details["archived"] = archived
        await self.persist()
        await self.emit("thread/archived" if archived else "thread/unarchived")
        return {"thread": self.summary()}

    async def discard(self):
        self.clear_caller()
        self.host.threads.pop(self.tid, None)
        if self.client and not self.client.reader.done():
            await self.client.request("session/close", sessionId=self.sid)

        def forget():
            with self.service.database.connection as db:
                db.execute("DELETE FROM agy_sessions WHERE machine_id=? AND thread_id=?", self.key)

        await self.service.database.run(forget)
        await self.emit("thread/deleted")
        return {"deleted": True}

    def state(self):
        return {
            "thread": self.summary(),
            "settings": self.settings.copy(),
            "tokenUsage": self.service.sessions.token_usage.get(self.key)
            or self.metadata.get("usage"),
            "goal": None,
            "goalSupported": False,
            "compactionIds": [],
            "retrying": None,
        }

    def page(self, cursor, limit):
        turns = self.transcript.turns
        end = int(cursor) if cursor else len(turns)
        start = max(0, end - limit)
        return {
            "thread": self.summary(),
            "data": deepcopy(turns[start:end][::-1]),
            "nextCursor": str(start) if start else None,
        }

    def items_page(self, cursor, limit):
        turns = self.transcript.turns
        entries = [{"turnId": turn["id"], "item": item} for turn in turns for item in turn["items"]]
        end = int(cursor.removeprefix("items:")) if cursor else len(entries)
        start = max(0, end - limit)
        page = {"data": entries[start:end][::-1], "nextCursor": str(start) if start else None}
        summaries = [{k: v for k, v in turn.items() if k != "items"} for turn in reversed(turns)]
        return deepcopy(
            self.service._assemble_item_page(*self.key, summaries, page, is_first_page=not cursor)
        )

    async def snapshot(self, cursor, limit, item_limit=None):
        result = {
            **self.state(),
            **(
                self.items_page(cursor, item_limit or 100)
                if item_limit or (cursor and cursor.startswith("items:"))
                else self.page(cursor, limit)
            ),
            "eventCursor": self.service.events.cursor(),
        }
        await self.service.database.run_read(
            self.service.records.annotate, *self.key, result["data"]
        )
        return result

    async def permission(self, client, request, params):
        tool = params["toolCall"]
        options = {opt["kind"]: opt["optionId"] for opt in params["options"]}
        decisions = {
            key: options[kind]
            for key, kind in (("accept", "allow_once"), ("decline", "reject_once"))
            if kind in options
        }
        identifier = str(uuid4())
        self.host.permissions[identifier] = (client, request, decisions)
        kind = "fileChange" if tool.get("kind") == "edit" else "commandExecution"
        await self.service._server_request(
            self.mid,
            {
                "id": identifier,
                "method": f"item/{kind}/requestApproval",
                "params": {
                    "threadId": self.tid,
                    "turnId": self.turn_id,
                    "itemId": tool.get("toolCallId"),
                    "command": tool.get("title")
                    or json.dumps(tool.get("rawInput"), ensure_ascii=False),
                    "cwd": self.details["cwd"],
                    "availableDecisions": [*decisions, "cancel"],
                },
            },
        )

    async def update(self, update):
        if self.replaying:
            self.transcript.replay(update, self.metadata.get("turns", {}))
            return
        if (
            update["sessionUpdate"] == "session_info_update"
            and update.get("title")
            and not self.metadata.get("name")
        ):
            self.details["name"] = update["title"]
            await self.emit("thread/name/updated", threadName=update["title"])
        if self.turn_id:
            for method, params in self.transcript.apply(update):
                if method == "thread/tokenUsage/updated":
                    self.metadata["usage"] = params["tokenUsage"]
                await self.emit(method, turnId=self.turn_id, **params)

    async def prompt(self, items):
        prompt = []
        for item in items:
            if item["type"] == "text":
                prompt.append({"type": "text", "text": item["text"]})
            elif item["type"] == "localImage":
                path = item["path"]
                image = await self.service.rpc(self.mid, "fs/readFile", {"path": path})
                prompt.append(
                    {
                        "type": "image",
                        "mimeType": mimetypes.guess_type(path)[0] or "image/png",
                        "data": image["dataBase64"],
                    }
                )
            elif item["type"] == "image" and item["url"].startswith("data:image/"):
                mime, data = item["url"].split(";base64,", 1)
                prompt.append({"type": "image", "mimeType": mime[5:], "data": data})
            else:
                raise NexusError("Antigravity 仅支持文本和图片")
        return prompt

    async def send(self, body):
        if self.details["archived"]:
            await self.archive(False)
        items = body.get("input") or [{"type": "text", "text": body.get("text", "")}]
        prompt = await self.prompt(items)
        client_id = body.get("clientUserMessageId") or str(uuid4())
        await self.service.database.run(
            self.service.records.record_origin,
            *self.key,
            client_id,
            body.get("actor", "human"),
            body.get("actorName"),
            body.get("delivery"),
        )
        if self.task:
            self.queue.append((body, items, prompt, client_id))
            return {"mode": "queued", "queued": True}
        return await self.start(body, items, prompt, client_id)

    async def start(self, body, items, prompt, client_id):
        if body.get("model") or body.get("effort") or body.get("reasoningEffort"):
            await self.configure(body)
            await self.emit("thread/settings/updated", threadSettings=self.settings.copy())
        turn = self.transcript.begin(
            items, {"status": "inProgress", "startedAt": time(), "clientId": client_id}
        )
        self.turn_id = turn["id"]
        self.details.update(
            status={"type": "active", "activeFlags": []},
            updatedAt=int(time()),
            recencyAt=int(time()),
        )
        if not self.details["preview"]:
            self.details["preview"] = next(
                (p["text"][:160] for p in prompt if p["type"] == "text"), ""
            )
        self.service.sessions.observed_threads.add(self.key)
        await self.emit("turn/started", turn={**turn, "items": []})
        user = turn["items"][0]
        for method in ("item/started", "item/completed"):
            await self.emit(method, turnId=self.turn_id, item=user)
        await self.emit(
            "nexus/message/submitted",
            turnId=self.turn_id,
            mode="start",
            clientUserMessageId=client_id,
            actor=body.get("actor", "human"),
            actorName=body.get("actorName"),
        )
        self.task = asyncio.create_task(self.run(prompt), name=f"agy-{self.sid}")
        return {"mode": "start", "turnId": self.turn_id}

    async def run(self, prompt):
        error = None
        try:
            result = await self.client.request("session/prompt", sessionId=self.sid, prompt=prompt)
            status = "interrupted" if result.get("stopReason") == "cancelled" else "completed"
        except NexusError as exc:
            status = "failed"
            error = exc.detail()
        async with self.service.turn_locks[self.key]:
            try:
                for key, request in list(self.service.pending_requests.items()):
                    if request["threadId"] == self.tid and request["machineId"] == self.mid:
                        self.host.permissions.pop(self.service.native_request_ids[key], None)
                        await self.service._resolve_request(key)
                self.details.update(
                    status={"type": "idle"},
                    updatedAt=int(time()),
                    recencyAt=int(time()),
                    lastCompletedAt=int(time()),
                )
                for method, params in self.transcript.finish(status, error):
                    await self.emit(method, turnId=self.turn_id, **params)
                turn = self.transcript.turns[-1]
                metadata = {key: value for key, value in turn.items() if key != "items"}
                metadata["clientId"] = turn["items"][0]["clientId"]
                self.metadata.setdefault("turns", {})[str(len(self.transcript.turns))] = metadata
                await self.persist()
                self.service.accounts.invalidate()
            finally:
                self.task = None
                self.turn_id = None
            if self.queue and not self.host.closing and not self.client.reader.done():
                await self.start(*self.queue.popleft())

    async def interrupt(self, turn_id):
        if self.turn_id and (not turn_id or self.turn_id == turn_id):
            self.queue.clear()
            await self.client.write(method="session/cancel", params={"sessionId": self.sid})
        return {}
