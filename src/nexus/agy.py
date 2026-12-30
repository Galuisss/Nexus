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
from .agy_agents import agent_row, children
from .agy_history import fork_point, replacement, retained_metadata, turn_index
from .agy_transcript import Transcript
from .errors import NexusError
from .messaging import bot_id
from .network import REVERSE_PORT
from .sides import SIDE_POLICY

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
        # A Nexus thread keeps its public address across edits. ACP events use the
        # native session id of the currently selected revision.
        self.routes = {}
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
        current = {meta["sessionId"]: tid for tid, meta in saved.items() if "sessionId" in meta}
        hidden = {sid for meta in saved.values() for sid in meta.get("previousSessions", [])}
        entries = [entry for entry in entries if entry["sessionId"] not in hidden]
        retained = {
            current.get(entry["sessionId"], "agy:" + entry["sessionId"]) for entry in entries
        }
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
            tid = current.get(entry["sessionId"], "agy:" + entry["sessionId"])
            if saved.get(tid, {}).get("deleted"):
                continue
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
            if thread.listed:
                summaries.append(thread.summary())
        for tid, meta in saved.items():
            parent = self.threads.get(meta.get("parentThreadId"))
            if parent and tid not in self.threads:
                self.threads[tid] = AgySession(self, tid, parent.details["cwd"], meta)
        await self.publish(summaries)

    async def agents(self, tid):
        current = await self.get(tid, load=False)
        root = await self.get(current.parent, load=False) if current.parent else current
        for sid, title, running in await children(self.machine, root.sid):
            child_id = "agy:" + sid
            if child_id not in self.threads:
                metadata = {
                    "parentThreadId": root.tid,
                    "name": None if title == "(untitled)" else title,
                }
                child = AgySession(self, child_id, root.details["cwd"], metadata)
                self.threads[child_id] = child
                await child.persist()
            child = self.threads[child_id]
            if not child.task:
                if child.details.get("externalRunning") and not running:
                    child.client = None
                    await self.service.events.publish(
                        self.mid, "nexus/history/changed", {"threadId": child_id}
                    )
                child.details["externalRunning"] = running
        members = [root, *(child for child in self.threads.values() if child.parent == root.tid)]
        return {
            "machineId": self.mid,
            "rootThreadId": root.tid,
            "currentThreadId": tid,
            "data": [agent_row(member) for member in members],
        }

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

    def options(self, cwd, token, *, side=False):
        url = (
            f"http://127.0.0.1:{REVERSE_PORT}"
            if self.machine.get("transport") == "ssh"
            else self.service.nexus_url
        )
        options = {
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

        if side:
            options["_meta"] = {"antigravity": {"systemPrompt": {"append": SIDE_POLICY}}}
        return options

    async def prepare(self, params, source=None, *, replace=False, side=False):
        connection = await self.connection()
        token = str(uuid4())
        cwd = params.get("cwd") or (source and source.details["cwd"])
        if not cwd:
            raise NexusError("请输入项目目录")
        options = self.options(cwd, token, side=side)
        count, point = fork_point(source.transcript.turns, params) if source else (0, None)
        if point:
            # Antigravity accepts JetBrains' nested ACP message-fork extension.
            options.setdefault("_meta", {})["jetbrains"] = {
                "air": {"fork": {"version": 1, "messageId": point}}
            }
        if source and count:
            result = await connection.request("session/fork", sessionId=source.sid, **options)
        else:
            result = await connection.request("session/new", **options)
        sid = result["sessionId"]
        tid = source.tid if replace else "agy:" + sid
        metadata = {}
        if source:
            metadata["turns"] = retained_metadata(source.metadata.get("turns", {}), count)
            if replace:
                for field in ("name", "forkedFromId", "parentThreadId"):
                    if field in source.metadata:
                        metadata[field] = source.metadata[field]
                metadata["previousSessions"] = [
                    *source.metadata.get("previousSessions", []),
                    source.sid,
                ]
                metadata["sessionId"] = sid
            else:
                metadata["forkedFromId"] = source.tid
        session = AgySession(self, tid, cwd, metadata)
        session.details["createdAt"] = source.details["createdAt"] if replace else int(time())
        if replace:
            session.details["name"] = source.details["name"]
        if side:
            session.details["threadSource"] = "nexus-side"
        self.routes[sid] = session
        session.transcript = Transcript()
        try:
            if point:
                # session/fork does not replay history. Read the native prefix before
                # publishing it, including on older CLIs that ignore fork points.
                session.replaying = True
                result = await connection.request("session/load", sessionId=sid, **options)
                session.replaying = False
                session.transcript.finish_message()
                prefix = session.transcript.turns
                if len(prefix) != count or prefix[-1]["items"][-1]["id"] != point:
                    raise NexusError("Antigravity 返回的分叉位置与所选消息不符", status_code=409)
            elif source and count:
                session.transcript.turns = deepcopy(source.transcript.turns)
            session.bind(connection, token, result)
            settings = source.settings if source else params
            effort = (
                settings.get("effort")
                or settings.get("reasoningEffort")
                or (settings.get("config") or {}).get("model_reasoning_effort")
            )
            await session.configure({**settings, "effort": effort})
        except BaseException:
            session.clear_caller()
            self.routes.pop(sid, None)
            if not connection.reader.done():
                await connection.request("session/close", sessionId=sid)
            raise
        return session

    async def create(self, params, source=None, *, side=False):
        session = await self.prepare(params, source, side=side)
        self.threads[session.tid] = session
        session.observe()
        await session.emit("thread/started", thread=session.summary())
        await session.persist()
        if source:
            await session.index_content()
        return {"thread": session.summary(), **session.settings}

    async def branch(self, tid, params, *, side=False):
        service = self.service
        async with service.fork_locks[self.mid], service.turn_locks[(self.mid, tid)]:
            source = await self.get(tid)
            saved = service.sides.saved.get(source.key)
            if side and saved:
                raise NexusError("请从主会话创建侧聊", status_code=409)
            if source.task and not (
                params.get("lastItemId") or params.get("lastTurnId") or params.get("beforeTurnId")
            ):
                params = {**params, "beforeTurnId": source.turn_id}
            if not side and not saved:
                name = await service._fork_name(self.mid, source.summary())
                result = await self.create(params, source)
                child = self.threads[result["thread"]["id"]]
                await child.rename(name)
                result["thread"]["name"] = name
                return result
            parent = saved["parent_thread_id"] if saved else tid
            number = service.sides.next_number(self.mid, parent)
            if saved:
                boundary = saved["inherited_turn_id"]
                context = await service.database.run_read(
                    service.sides._read_shared_context, self.mid, tid
                )
            else:
                turns = source.transcript.turns
                context = turns[:-1] if source.task else turns
                boundary = context[-1]["id"] if context else None
            result = await self.create(params, source, side=True)
            child = self.threads[result["thread"]["id"]]
            await child.rename(f"侧聊 {number}")
            result["thread"] = child.summary()
            return await service.sides.record(
                self.mid, result, parent, boundary, context or [], number
            )

    async def rewrite(self, tid, turn_id, item_id, body, *, edit=False):
        source = await self.get(tid)
        source.require_control()
        if source.parent:
            raise NexusError("Antigravity 不支持此操作", status_code=409)
        active = source.task
        turns = source.transcript.turns
        turn = turns[turn_index(turns, turn_id)]
        updated = replacement(turn, item_id, body, edit=edit)
        prompt = await source.prompt(updated["input"])
        # A finishing turn needs the same lock to record its final status.
        if active and source.task is active:
            await source.interrupt(source.turn_id)
            await asyncio.shield(active)
        async with self.service.turn_locks[source.key]:
            if source is not self.threads.get(tid) or source.task:
                raise NexusError("会话已开始执行其他消息，请停止后重新发送", status_code=409)
            session = await self.prepare(
                {"beforeTurnId": turn_id},
                source,
                replace=True,
                side=self.service.sides.has_side(*source.key),
            )
            source.clear_caller()
            self.routes.pop(source.sid, None)
            self.threads[tid] = session
            session.observe()
            await session.emit("thread/reverted")
            await session.persist()
            await session.index_content()
            try:
                await source.client.request("session/close", sessionId=source.sid)
            except NexusError as exc:
                logger.warning("Closing previous Antigravity revision %s: %s", source.sid, exc)
            return await session.send(updated, prompt=prompt)

    async def on_message(self, client, message):
        params = message.get("params", {})
        thread = self.routes.get(params.get("sessionId"))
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
        if method == "thread/compact/start":
            return await self.service.send_message(self.mid, tid, {"text": "/compact"})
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
        self.sid = metadata.get("sessionId", tid.removeprefix("agy:"))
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
        if "forkedFromId" in metadata:
            self.details["forkedFromId"] = metadata["forkedFromId"]
        if self.service.sides.has_side(*self.key):
            self.details["threadSource"] = "nexus-side"
        self.parent = metadata.get("parentThreadId")
        if self.parent:
            self.details.update(
                agentPath="/root/" + (self.details["name"] or tid[-6:]),
                source={"subAgent": {"thread_spawn": {"parent_thread_id": self.parent}}},
            )
        self.commands = []
        self.native_time = None
        self.client = None
        self.token = None
        self.settings = {}
        self.transcript = None
        self.replaying = False
        self.queue = deque()
        self.task = None
        self.turn_id = None

    @property
    def listed(self):
        return not self.parent and self.details.get("threadSource") != "nexus-side"

    def summary(self):
        thread = {**self.details, "machineId": self.mid, "machineName": self.host.machine["name"]}
        if self.service.sides.has_side(*self.key):
            thread["sideConversation"] = self.service.sides.metadata(
                *self.key, include_context=False
            )
        return thread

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

    def observe(self):
        self.service.sessions.thread_settings[self.key] = self.settings.copy()
        self.service.sessions.observed_threads.add(self.key)
        self.service.sessions.remember_thread(self.mid, self.summary())

    async def load(self):
        client = await self.host.connection()
        if client is self.client:
            return
        self.host.routes[self.sid] = self
        self.transcript = Transcript()
        self.replaying = True
        token = str(uuid4())
        try:
            options = self.host.options(
                self.details["cwd"], token, side=self.service.sides.has_side(*self.key)
            )
            result = await client.request("session/load", sessionId=self.sid, **options)
            self.transcript.finish_message()
        finally:
            self.replaying = False
        self.bind(client, token, result)
        if settings := self.metadata.get("settings"):
            try:
                await self.configure(settings)
            except NexusError as exc:
                logger.warning("Antigravity settings %s: %s", self.tid, exc)
        self.observe()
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

    def require_control(self):
        if self.details.get("externalRunning"):
            raise NexusError("此任务由外部 agy 进程运行", status_code=409)

    async def change(self, settings, save_defaults):
        self.require_control()
        if settings.keys() - {"model", "effort", "reasoningEffort", "agyMode"}:
            raise NexusError("Antigravity 不支持此操作", status_code=409)
        async with self.service.turn_locks[self.key]:
            if self.host.threads.get(self.tid) is not self:
                raise NexusError("找不到这个会话", status_code=404)
            await self.configure(settings)
            if not self.parent:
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
        self.service.sessions.remember_thread(self.mid, self.summary())
        if self.listed:
            await self.host.publish([self.summary()])

    async def index_content(self):
        if not self.listed:
            return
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
        if self.parent:
            self.details["agentPath"] = "/root/" + (name or self.tid[-6:])
        await self.persist()
        await self.emit("thread/name/updated", threadName=name)
        return {}

    async def archive(self, archived):
        if self.parent:
            raise NexusError("Antigravity 不支持此操作", status_code=409)
        if self.task:
            raise NexusError("请先停止当前任务", status_code=409)
        self.metadata["archived"] = self.details["archived"] = archived
        await self.persist()
        await self.emit("thread/archived" if archived else "thread/unarchived")
        return {"thread": self.summary()}

    async def discard(self):
        self.clear_caller()
        self.host.threads.pop(self.tid, None)
        self.host.routes.pop(self.sid, None)
        if self.client and not self.client.reader.done():
            await self.client.request("session/close", sessionId=self.sid)

        def forget():
            with self.service.database.connection as db:
                db.execute("DELETE FROM agy_sessions WHERE machine_id=? AND thread_id=?", self.key)

        if self.service.sides.has_side(*self.key):
            self.metadata["deleted"] = True
            await self.service.database.run(self.save, json.dumps(self.metadata))
        else:
            await self.service.database.run(forget)
        await self.emit("thread/deleted")
        return {"deleted": True}

    def state(self):
        return {
            "thread": self.summary(),
            "settings": {**self.settings, "agyCommands": self.commands},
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
        result = self.service.sides.visible(*self.key, result)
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
        if update["sessionUpdate"] == "available_commands_update":
            self.commands = update["availableCommands"]
            if self.host.threads.get(self.tid) is self:
                await self.emit(
                    "nexus/thread/settings/updated", threadSettings={"agyCommands": self.commands}
                )
            return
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

    async def send(self, body, *, prompt=None):
        self.require_control()
        if self.details["archived"]:
            await self.archive(False)
        items = body.get("input") or [{"type": "text", "text": body.get("text", "")}]
        if prompt is None:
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
        if self.metadata.get("previousSessions"):
            # Replacing an old turn must not complete waits for its old ID.
            turn["id"] = str(uuid4())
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
        self.require_control()
        if self.turn_id and (not turn_id or self.turn_id == turn_id):
            self.queue.clear()
            await self.client.write(method="session/cancel", params={"sessionId": self.sid})
        return {}
