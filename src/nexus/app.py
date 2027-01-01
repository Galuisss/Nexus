"""HTTP and event interfaces shared by the Web UI and automation clients."""

from __future__ import annotations

import asyncio
import gzip
import json
import logging
import os
import time
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from typing import Literal
from urllib.parse import quote

from fastapi import Body, FastAPI, Query, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import (
    FileResponse,
    JSONResponse,
    RedirectResponse,
    Response,
    StreamingResponse,
)
from starlette.background import BackgroundTask

from . import __version__
from .access import EntryAccessMiddleware, entry_security
from .acp import is_agy
from .agy_agents import update_running
from .assets import FrontendAssets
from .commands import CommandRequest, ScreenshotRequest
from .context_usage import context_usage
from .core import NexusError, SessionService
from .developer_inputs import developer_inputs
from .diagnostics import ClientConnectionEvent, RequestDiagnostics
from .files import (
    FileCreate,
    FilePreviewSession,
    FileRename,
    TextFileEdit,
    file_info,
    parse_upload_request,
    preview_media_type,
)
from .mcp_server import create_mcp_server
from .messaging import bot_id
from .network import entry_urls, https_url
from .responses_socket import proxy_websocket
from .terminals import TerminalRequest

logger = logging.getLogger(__name__)


class FastGZipMiddleware:
    """Compress large non-streaming HTTP responses while leaving SSE and proxies untouched."""

    def __init__(self, app, minimum_size: int = 1024, compresslevel: int = 1):
        self.app = app
        self.minimum_size = minimum_size
        self.compresslevel = compresslevel

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        path = scope.get("path", "")
        if path == "/api/events" or path.startswith("/api/tool-context/"):
            return await self.app(scope, receive, send)
        accepts_gzip = False
        for key, value in scope.get("headers", ()):
            if key.lower() == b"accept-encoding" and b"gzip" in value.lower():
                accepts_gzip = True
                break
        if not accepts_gzip:
            return await self.app(scope, receive, send)

        initial_message = None
        passthrough = False
        body_chunks: list[bytes] = []

        async def send_wrapper(message):
            nonlocal initial_message, passthrough
            if message["type"] == "http.response.start":
                headers = message.get("headers", [])
                content_type = ""
                encoded = False
                for k, v in headers:
                    kl = k.lower()
                    if kl == b"content-type":
                        content_type = v.decode("latin-1").lower()
                    elif kl == b"content-encoding":
                        encoded = True
                if (
                    encoded
                    or "text/event-stream" in content_type
                    or content_type.startswith(("image/", "audio/", "video/", "font/"))
                    or message["status"] in {204, 304}
                ):
                    passthrough = True
                    await send(message)
                else:
                    initial_message = message
                return
            if message["type"] == "http.response.body":
                if passthrough or initial_message is None:
                    await send(message)
                    return
                body_chunks.append(message.get("body", b""))
                if message.get("more_body", False):
                    return
                raw = b"".join(body_chunks)
                body_chunks.clear()
                headers = list(initial_message.get("headers", []))
                if len(raw) >= self.minimum_size:
                    compressed = gzip.compress(raw, compresslevel=self.compresslevel)
                    headers = [
                        (k, v)
                        for k, v in headers
                        if k.lower() not in {b"content-length", b"content-encoding"}
                    ]
                    headers.append((b"content-encoding", b"gzip"))
                    headers.append((b"content-length", str(len(compressed)).encode()))
                    if not any(k.lower() == b"vary" for k, _ in headers):
                        headers.append((b"vary", b"Accept-Encoding"))
                    await send({**initial_message, "headers": headers})
                    await send(
                        {"type": "http.response.body", "body": compressed, "more_body": False}
                    )
                else:
                    await send(initial_message)
                    await send({"type": "http.response.body", "body": raw, "more_body": False})
                initial_message = None
                return
            await send(message)

        await self.app(scope, receive, send_wrapper)


def create_app(
    data_dir: Path | None = None,
    demo: bool = False,
    nexus_url: str = "http://127.0.0.1:8765",
    tailscale_only: bool = False,
    static_dir: Path | None = None,
    allowed_urls: list[str] | None = None,
    demo_config: Path | None = None,
) -> FastAPI:
    security = entry_security(entry_urls(nexus_url, allowed_urls or []))
    directory = data_dir or Path(
        os.environ.get("NEXUS_DATA_DIR", Path.home() / ".local/share/nexus")
    )
    service = SessionService(
        Path(directory), demo=demo, nexus_url=nexus_url, demo_config=demo_config
    )
    mcp = create_mcp_server(nexus_url, agy_callers=service.agy.callers)
    mcp_app = mcp.streamable_http_app(
        stateless_http=True,
        json_response=True,
        host="0.0.0.0",
        transport_security=security,
    )

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        async with mcp.session_manager.run():
            await service.start()
            try:
                yield
            finally:
                await service.close()

    app = FastAPI(
        title="Nexus",
        description="Control Codex and Antigravity sessions across your machines.",
        version=__version__,
        lifespan=lifespan,
    )
    app.state.service = service
    app.add_middleware(FastGZipMiddleware)
    app.add_middleware(EntryAccessMiddleware, security=security)
    app.add_middleware(RequestDiagnostics)

    @app.exception_handler(NexusError)
    async def handle_nexus_error(request: Request, error: NexusError):
        return JSONResponse({"error": error.detail()}, status_code=error.status_code)

    @app.get("/api/config")
    async def config():
        return {
            "app": "Nexus",
            "version": __version__,
            "demo": service.demo,
            "features": service.tool_context.features(),
        }

    @app.get("/api/features")
    async def features():
        return service.tool_context.features()

    @app.patch("/api/features")
    async def update_features(body: dict = Body(...)):
        return await service.tool_context.update_features(body)

    @app.api_route("/api/tool-context/{token}/{path:path}", methods=["GET", "POST"])
    async def tool_context_proxy(token: str, path: str, request: Request):
        return await service.tool_context.proxy(token, path, request)

    @app.websocket("/api/tool-context/{token}/{path:path}")
    async def tool_context_websocket(websocket: WebSocket, token: str, path: str):
        await proxy_websocket(service.tool_context, websocket, token, path)

    @app.get("/api/session-defaults")
    async def session_defaults():
        return service.store.session_defaults

    @app.get("/api/health")
    async def health():
        state = service.health()
        return JSONResponse(state, status_code=200 if state["status"] == "ok" else 503)

    @app.post("/api/client-events", status_code=204)
    async def client_event(body: ClientConnectionEvent, request: Request):
        logger.info(
            "Client connection peer=%s reason=%s failures=%d silent_ms=%.0f elapsed_ms=%.0f",
            request.client.host if request.client else "",
            body.reason,
            body.failures,
            body.silent_ms,
            body.elapsed_ms,
        )

    @app.get("/api/push/key")
    async def push_key():
        return {"publicKey": service.push.public_key()}

    @app.post("/api/push/subscriptions")
    async def subscribe_push(request: Request, body: dict = Body(...)):
        service.push.public_key()
        subject = os.environ.get("NEXUS_PUSH_SUBJECT") or str(request.base_url).rstrip("/")
        service.push.subscribe(body, subject)
        service.observe_active()
        return {"subscribed": True}

    @app.delete("/api/push/subscriptions")
    async def unsubscribe_push(body: dict = Body(...)):
        service.push.unsubscribe(body["endpoint"])
        return {"subscribed": False}

    @app.post("/api/push/test")
    async def test_push(body: dict = Body(...)):
        await service.push.send(
            body["endpoint"],
            {
                "title": "Nexus 测试通知",
                "body": "任务完成后会在这里提醒你。",
                "tag": f"nexus-test-{body.get('testId', 'test')}",
                "url": "/",
                "testId": body.get("testId"),
            },
        )
        return {"sent": True}

    @app.get("/api/machines")
    async def machines():
        return {"machines": await service.machines()}

    @app.get("/api/accounts/usage")
    async def account_usage(refresh: bool = False):
        return JSONResponse(
            await service.accounts.read(refresh=refresh), headers={"Cache-Control": "no-store"}
        )

    @app.get("/api/threads/resolve")
    async def resolve_thread(threadId: str, machineId: str | None = None):
        return await service.messaging.resolve(threadId, machineId)

    @app.post("/api/messages")
    async def send_agent_message(body: dict = Body(...)):
        return await service.messaging.send(body)

    @app.get("/api/groups")
    async def groups():
        groups = service.messaging.groups()
        return {
            "groups": groups,
            "creationOrder": list(groups),
            "summaries": await service.database.run(service.messaging.messages.summaries),
        }

    @app.get("/api/bots")
    async def bots():
        return {"data": await service.messaging.bots()}

    @app.put("/api/machines/{machine_id}/threads/{thread_id}/groups")
    async def set_thread_groups(
        machine_id: str, thread_id: str, names: list[str] = Body(..., embed=True)
    ):
        return await service.messaging.set_thread_groups(machine_id, thread_id, names)

    @app.get("/api/groups/{name}/messages")
    async def group_messages(
        name: str, before: int | None = None, limit: int = Query(50, ge=1, le=200)
    ):
        return await service.database.run(service.messaging.history, name, before, limit)

    @app.post("/api/groups/{name}/messages")
    async def send_group_user_message(name: str, body: dict = Body(...)):
        if not body.get("text", "").strip():
            raise NexusError("请填写消息")
        return await service.messaging.send(
            {
                "groupName": name,
                "senderKind": "human",
                "text": body["text"],
                "clientMessageId": body.get("clientMessageId"),
            }
        )

    @app.put("/api/groups/{name}")
    async def set_group(
        name: str, thread_ids: list[str] = Body(..., embed=True, alias="threadIds")
    ):
        return await service.messaging.set_group(name, thread_ids)

    @app.delete("/api/groups/{name}")
    async def delete_group(name: str):
        return await service.messaging.delete_group(name)

    async def run_command(request: Request, operation):
        command = asyncio.create_task(operation)

        async def wait_for_disconnect():
            while (await request.receive())["type"] != "http.disconnect":
                pass

        disconnected = asyncio.create_task(wait_for_disconnect())
        try:
            done, _ = await asyncio.wait(
                {command, disconnected}, return_when=asyncio.FIRST_COMPLETED
            )
            if command in done:
                return await command
            raise NexusError("命令请求已取消", status_code=499)
        finally:
            command.cancel()
            disconnected.cancel()
            await asyncio.gather(command, disconnected, return_exceptions=True)

    @app.post("/api/machines/{machine_id}/commands")
    async def execute_command(machine_id: str, body: CommandRequest, request: Request):
        return await run_command(
            request,
            service.commands.execute(
                machine_id,
                body.command,
                body.cwd,
                body.timeout_seconds,
            ),
        )

    @app.post("/api/machines/{machine_id}/screenshot")
    async def capture_screenshot(machine_id: str, body: ScreenshotRequest, request: Request):
        png, path = await run_command(
            request,
            service.commands.screenshot(
                machine_id,
                body.serial,
                body.timeout_seconds,
                include_path=body.include_path,
            ),
        )
        headers = {"Cache-Control": "no-store"}
        if path is not None:
            headers["X-Nexus-Screenshot-Path"] = quote(path)
        return Response(png, media_type="image/png", headers=headers)

    @app.get("/api/machines/{machine_id}/phone-numbers")
    async def get_phone_numbers(
        machine_id: str,
        request: Request,
        serial: str | None = None,
        timeoutSeconds: float = Query(15, gt=0),
    ):
        result = await run_command(
            request,
            service.commands.phone_numbers(
                machine_id,
                serial,
                timeoutSeconds,
            ),
        )
        return JSONResponse(result, headers={"Cache-Control": "no-store"})

    @app.get("/api/terminals")
    async def list_terminals():
        return {"data": service.terminals.list()}

    @app.post("/api/machines/{machine_id}/terminals", status_code=201)
    async def create_terminal(machine_id: str, body: TerminalRequest):
        return await service.terminals.create(machine_id, body)

    @app.delete("/api/terminals/{terminal_id}", status_code=204)
    async def delete_terminal(terminal_id: str):
        await service.terminals.delete(terminal_id)

    @app.get("/api/terminals/{terminal_id}/history")
    async def terminal_history(
        terminal_id: str,
        after: int | None = Query(default=None, ge=0),
        before: int | None = Query(default=None, ge=0),
    ):
        terminal = service.terminals.get(terminal_id)
        return JSONResponse(
            await terminal.history_page(after, before), headers={"Cache-Control": "no-store"}
        )

    @app.websocket("/api/terminals/{terminal_id}/stream")
    async def terminal_stream(websocket: WebSocket, terminal_id: str):
        try:
            terminal = service.terminals.get(terminal_id)
        except NexusError:
            await websocket.close(code=1008, reason="终端已关闭")
            return
        await websocket.accept()
        try:
            await terminal.stream(websocket)
        except WebSocketDisconnect:
            pass
        finally:
            with suppress(RuntimeError, OSError, WebSocketDisconnect):
                await websocket.close()

    @app.post("/api/machines", status_code=201)
    async def add_machine(body: dict = Body(...)):
        return await service.add_machine(body)

    @app.patch("/api/machines/{machine_id}")
    async def update_machine(machine_id: str, body: dict = Body(...)):
        return await service.update_machine(machine_id, body)

    @app.delete("/api/machines/{machine_id}")
    async def remove_machine(machine_id: str):
        await service.remove_machine(machine_id)
        return {"removed": True}

    @app.post("/api/machines/{machine_id}/projects", status_code=201)
    async def add_project(machine_id: str, body: dict = Body(...)):
        return await service.add_project(
            machine_id, body.get("cwd", ""), create_directory=body.get("createDirectory") is True
        )

    @app.delete("/api/machines/{machine_id}/projects")
    async def remove_project(machine_id: str, body: dict = Body(...)):
        return await service.remove_project(machine_id, body.get("cwd", ""))

    @app.get("/api/machines/{machine_id}/directories")
    async def directories(machine_id: str, path: str = "~"):
        return await service.directories(machine_id, path)

    @app.get("/api/machines/{machine_id}/files")
    async def list_files(
        machine_id: str,
        path: str = "~",
        searchTerm: str = "",
        mode: Literal["title", "content", "both"] = "title",
    ):
        return await service.files.list(machine_id, path, searchTerm, mode)

    @app.post("/api/machines/{machine_id}/files")
    async def upload_files(machine_id: str, request: Request):
        try:
            spool_dir = service.files.staging_root()
        except OSError as exc:
            logger.exception("Failed to prepare upload staging directory")
            raise NexusError(str(exc), status_code=500) from exc
        form, directory, files, overwrite, relative_paths, directories = await parse_upload_request(
            request, spool_dir
        )
        try:
            return await service.files.upload(
                machine_id,
                directory,
                files,
                overwrite,
                relative_paths=relative_paths,
                directories=directories,
            )
        finally:
            await form.close()

    @app.put("/api/machines/{machine_id}/files/text")
    async def edit_text_file(machine_id: str, body: TextFileEdit):
        return await service.files.edit_text(machine_id, body)

    @app.post("/api/machines/{machine_id}/files/create", status_code=201)
    async def create_file(machine_id: str, body: FileCreate):
        return await service.files.create(machine_id, body)

    @app.post("/api/machines/{machine_id}/files/rename")
    async def rename_file(machine_id: str, body: FileRename):
        return await service.files.rename(machine_id, body)

    @app.post("/api/machines/{machine_id}/files/preview-session")
    async def create_preview_session(machine_id: str, body: FilePreviewSession):
        return service.files.preview_session(machine_id, body.path)

    @app.api_route("/api/preview/{token}/{rel_path:path}", methods=["GET", "HEAD"])
    async def preview_file(token: str, rel_path: str, request: Request):
        local, staging = await service.files.preview_file(token, rel_path)
        headers = {
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
            "Referrer-Policy": "no-referrer",
            "Cross-Origin-Opener-Policy": "same-origin",
            "Content-Security-Policy": (
                "sandbox allow-scripts allow-forms allow-modals "
                "allow-popups allow-popups-to-escape-sandbox allow-downloads"
            ),
            "Vary": "Origin",
        }
        if request.headers.get("origin") == "null":
            headers["Access-Control-Allow-Origin"] = "*"
        return FileResponse(
            local,
            filename=local.name,
            media_type=preview_media_type(local),
            content_disposition_type="inline",
            headers=headers,
            background=BackgroundTask(staging.cleanup) if staging else None,
        )

    @app.api_route("/api/machines/{machine_id}/files/download", methods=["GET", "HEAD"])
    async def download_file(machine_id: str, path: str, preview: bool = False):
        local, staging = await service.files.download(machine_id, path)
        info = file_info(local)
        return FileResponse(
            local,
            filename=info["name"],
            media_type=info["mimeType"],
            content_disposition_type="inline"
            if preview and info["mimeType"].startswith("image/")
            else "attachment",
            headers={
                "Cache-Control": "no-store",
                "X-Content-Type-Options": "nosniff",
                "Content-Security-Policy": "sandbox",
            },
            background=BackgroundTask(staging.cleanup) if staging else None,
        )

    @app.post("/api/files/transfer")
    async def transfer_files(body: dict = Body(...)):
        return await service.files.transfer(
            body["sourceMachineId"],
            body["sourcePaths"],
            body["targetMachineId"],
            body["targetDirectory"],
            recursive=body.get("recursive", False),
            overwrite=body.get("overwrite", False),
        )

    @app.post("/api/machines/{machine_id}/connect")
    async def connect_machine(machine_id: str):
        return await service.connect_machine(machine_id)

    @app.post("/api/machines/{machine_id}/disconnect")
    async def disconnect_machine(machine_id: str):
        return await service.disconnect_machine(machine_id)

    @app.post("/api/machines/{machine_id}/reconnect")
    async def reconnect_machine(machine_id: str):
        return await service.reconnect_machine(machine_id)

    @app.get("/api/search")
    async def search_threads(
        searchTerm: str = Query(min_length=1),
        mode: Literal["title", "content", "both", "id"] = "title",
        view: Literal["recent", "working", "waiting"] = "recent",
        machineId: str | None = None,
        cwd: str | None = None,
        archived: bool | None = None,
        cursor: str | None = None,
        limit: int = Query(default=10, ge=1),
    ):
        return await service.search_threads(
            searchTerm,
            mode,
            view,
            machine_id=machineId,
            cwd=cwd,
            archived=archived,
            cursor=cursor,
            limit=limit,
        )

    @app.post("/api/search/sync")
    async def sync_search(machineId: str | None = None):
        machines = [service.machine(machineId)] if machineId else await service.machines()
        for machine in machines:
            service.search_sync.wake(machine["id"])
        return {"syncing": any(machine["id"] in service.search_sync.tasks for machine in machines)}

    @app.get("/api/threads")
    async def threads(
        machineId: str | None = None,
        scope: str = "loaded",
        cwd: str | None = None,
        archived: bool | None = None,
        searchTerm: str | None = None,
        limit: int = Query(default=50, ge=1),
    ):
        params = {"scope": scope, "archived": archived, "limit": limit}
        if cwd:
            params["cwd"] = cwd
        if searchTerm:
            params["searchTerm"] = searchTerm
        result = await service.list_threads(machineId, params)
        if machineId:
            return {
                "data": result["data"],
                "errors": [],
                "nextCursors": {machineId: result["nextCursor"]}
                if result.get("nextCursor")
                else {},
            }
        return result

    @app.get("/api/machines/{machine_id}/threads")
    async def machine_threads(
        machine_id: str,
        scope: str = "loaded",
        cwd: str | None = None,
        archived: bool | None = None,
        searchTerm: str | None = None,
        cursor: str | None = None,
        limit: int = Query(default=50, ge=1),
    ):
        params = {"scope": scope, "archived": archived, "limit": limit}
        if cwd:
            params["cwd"] = cwd
        if cursor:
            params["cursor"] = cursor
        if searchTerm:
            params["searchTerm"] = searchTerm
        return await service.list_threads(machine_id, params)

    @app.post("/api/machines/{machine_id}/threads", status_code=201)
    async def create_thread(machine_id: str, body: dict = Body(...)):
        params = {"threadSource": "nexus", **body}
        name = params.pop("name", None)
        default_fields = params.pop("saveDefaults", [])
        effort = params.pop("effort", params.pop("reasoningEffort", None))
        if effort is not None:
            params["config"] = {**(params.get("config") or {}), "model_reasoning_effort": effort}
        await service.apply_session_defaults(machine_id, params)
        result = await service.rpc(machine_id, "thread/start", params)
        if not is_agy(result["thread"]["id"]) and (
            "maxSubagents" in body
            or not (body.get("config") or {}).get("agents.max_concurrent_threads_per_session")
        ):
            await service.database.run(
                service.agent_limits.creation_override,
                machine_id,
                result["thread"]["id"],
                body.get("maxSubagents"),
            )
        result["thread"]["botId"] = bot_id(result["thread"]["id"])
        await service.add_project(machine_id, result["thread"]["cwd"])
        if name:
            await service.rpc(
                machine_id,
                "thread/name/set",
                {"threadId": result["thread"]["id"], "name": name},
            )
            result["thread"]["name"] = name
        if default_fields:
            service.remember_session_defaults(result, default_fields)
        return {**result, "machineId": machine_id}

    @app.get("/api/machines/{machine_id}/threads/{thread_id}")
    async def read_thread(machine_id: str, thread_id: str):
        return await service.read_thread(machine_id, thread_id)

    @app.get("/api/machines/{machine_id}/threads/{thread_id}/history")
    async def history(
        machine_id: str,
        thread_id: str,
        cursor: str | None = None,
        limit: int = 30,
        itemLimit: int | None = Query(default=None, ge=1, le=500),
    ):
        return await service.history(
            machine_id, thread_id, cursor=cursor, limit=limit, item_limit=itemLimit
        )

    @app.get("/api/machines/{machine_id}/threads/{thread_id}/goal")
    async def read_goal(machine_id: str, thread_id: str):
        return await service.read_goal(machine_id, thread_id)

    @app.put("/api/machines/{machine_id}/threads/{thread_id}/goal")
    async def update_goal(machine_id: str, thread_id: str, body: dict = Body(...)):
        return await service.update_goal(machine_id, thread_id, body)

    @app.post("/api/machines/{machine_id}/threads/{thread_id}/goal/resume")
    async def resume_goal(machine_id: str, thread_id: str, body: dict = Body(default={})):
        return await service.update_goal(machine_id, thread_id, {**body, "status": "active"})

    @app.post("/api/machines/{machine_id}/threads/{thread_id}/goal/stop")
    async def stop_goal(machine_id: str, thread_id: str, body: dict = Body(default={})):
        return await service.stop_goal(machine_id, thread_id, body.get("origin", "user"))

    @app.delete("/api/machines/{machine_id}/threads/{thread_id}/goal")
    async def clear_goal(machine_id: str, thread_id: str, body: dict = Body(default={})):
        async with service.turn_locks[(machine_id, thread_id)]:
            await service.agent_limits.goal_changed(machine_id, thread_id)
            return await service.rpc(
                machine_id,
                "thread/goal/clear",
                {"threadId": thread_id, "origin": body.get("origin", "user")},
            )

    @app.get("/api/machines/{machine_id}/threads/{thread_id}/state")
    async def thread_state(machine_id: str, thread_id: str, includeSharedContext: bool = True):
        return await service.thread_state(
            machine_id, thread_id, include_shared_context=includeSharedContext
        )

    @app.get("/api/machines/{machine_id}/threads/{thread_id}/agents")
    async def thread_agents(machine_id: str, thread_id: str, runningOnly: bool = False):
        tree = (
            await service.agy.host(machine_id).agents(thread_id)
            if is_agy(thread_id)
            else await service.agent_limits.list_agents(machine_id, thread_id)
        )
        if runningOnly:
            tree = {**tree, "data": [agent for agent in tree["data"] if agent["running"]]}
        return JSONResponse(tree, headers={"Cache-Control": "no-store"})

    @app.patch("/api/machines/{machine_id}/threads/{thread_id}/agents/settings")
    async def subagent_settings(machine_id: str, thread_id: str, body: dict = Body(...)):
        if is_agy(thread_id):
            return await update_running(service.agy.host(machine_id), thread_id, body)
        return await service.agent_limits.update_subagent_settings(machine_id, thread_id, body)

    @app.post("/api/machines/{machine_id}/threads/{thread_id}/agent-control/hook")
    async def agent_control_hook(machine_id: str, thread_id: str, body: dict = Body(...)):
        return await service.agent_limits.hook(
            machine_id,
            thread_id,
            body["event"],
            body.get("toolName", ""),
            body.get("toolInput"),
        )

    @app.post("/api/machines/{machine_id}/threads/{thread_id}/agent-control/handoff")
    async def complete_agent_handoff(machine_id: str, thread_id: str):
        return await service.agent_limits.complete(machine_id, thread_id)

    @app.post("/api/machines/{machine_id}/threads/{thread_id}/agent-control/reload")
    async def reload_agent_runtime(machine_id: str, thread_id: str):
        await service.agent_limits.reload(machine_id, thread_id)
        return await service.thread_state(machine_id, thread_id)

    @app.post("/api/machines/{machine_id}/threads/{thread_id}/agent-control/resume")
    async def resume_agent_tree(machine_id: str, thread_id: str):
        key, _ = await service.agent_limits.ensure(machine_id, thread_id)
        if key[1] != thread_id:
            raise NexusError("请先恢复主代理", status_code=409)
        return await service.send_message(machine_id, thread_id, {"input": [], "actor": "human"})

    @app.get("/api/machines/{machine_id}/threads/{thread_id}/developer-inputs")
    async def thread_developer_inputs(machine_id: str, thread_id: str, preview: bool = False):
        return await developer_inputs(service, machine_id, thread_id, preview=preview)

    @app.get("/api/machines/{machine_id}/threads/{thread_id}/context-usage")
    async def thread_context_usage(machine_id: str, thread_id: str):
        return await context_usage(service, machine_id, thread_id)

    @app.get("/api/machines/{machine_id}/threads/{thread_id}/snapshot")
    async def thread_snapshot(
        machine_id: str,
        thread_id: str,
        limit: int = Query(default=30, ge=1),
        itemLimit: int | None = Query(default=None, ge=1, le=500),
        includeSharedContext: bool = True,
    ):
        return await service.snapshot(
            machine_id,
            thread_id,
            limit,
            item_limit=itemLimit,
            include_shared_context=includeSharedContext,
        )

    @app.get("/api/machines/{machine_id}/threads/{thread_id}/shared-context")
    async def thread_shared_context(
        machine_id: str,
        thread_id: str,
        limit: int = Query(default=100, ge=1, le=500),
        before: int | None = Query(default=None, ge=0),
    ):
        return await service.sides.shared_context(machine_id, thread_id, limit=limit, before=before)

    @app.get("/api/machines/{machine_id}/threads/{thread_id}/wait")
    async def wait_thread(
        machine_id: str,
        thread_id: str,
        timeoutSeconds: float = Query(default=60, ge=0),
        turnId: str | None = None,
    ):
        return await service.wait_for_thread(machine_id, thread_id, timeoutSeconds, turnId)

    @app.post("/api/machines/{machine_id}/threads/{thread_id}/wait")
    async def notify_thread(
        machine_id: str,
        thread_id: str,
        callerThreadId: str = Body(..., min_length=1),
        turnId: str | None = Body(None),
    ):
        return await service.wait_for_thread(
            machine_id, thread_id, turn_id=turnId, notify_thread_id=callerThreadId
        )

    @app.patch("/api/machines/{machine_id}/threads/{thread_id}/settings")
    async def thread_settings(machine_id: str, thread_id: str, body: dict = Body(...)):
        settings = dict(body)
        default_fields = settings.pop("saveDefaults", [])
        return await service.update_thread_settings(machine_id, thread_id, settings, default_fields)

    @app.post("/api/machines/{machine_id}/threads/{thread_id}/compact")
    async def compact_thread(machine_id: str, thread_id: str):
        return await service.rpc(machine_id, "thread/compact/start", {"threadId": thread_id})

    @app.post("/api/machines/{machine_id}/threads/{thread_id}/review")
    async def review_thread(machine_id: str, thread_id: str, body: dict = Body(default={})):
        return await service.rpc(
            machine_id,
            "review/start",
            {"target": {"type": "uncommittedChanges"}, **body, "threadId": thread_id},
        )

    @app.get("/api/machines/{machine_id}/threads/{thread_id}/skills")
    async def skills(machine_id: str, thread_id: str):
        state = await service.thread_state(machine_id, thread_id)
        return await service.rpc(machine_id, "skills/list", {"cwds": [state["thread"]["cwd"]]})

    @app.get("/api/machines/{machine_id}/threads/{thread_id}/mcp")
    async def mcp_servers(machine_id: str, thread_id: str):
        if is_agy(thread_id):
            await service.agy.host(machine_id).get(thread_id)
            tools = await mcp.list_tools()
            return {
                "data": [
                    {
                        "name": "nexus",
                        "tools": [
                            {"name": tool.name, "description": tool.description} for tool in tools
                        ],
                    }
                ]
            }
        return await service.rpc(machine_id, "mcpServerStatus/list", {"threadId": thread_id})

    @app.get("/api/machines/{machine_id}/threads/{thread_id}/diff")
    async def workspace_diff(machine_id: str, thread_id: str):
        state = await service.thread_state(machine_id, thread_id)
        cwd = state["thread"]["cwd"]

        async def git(arguments: list[str]):
            return await service.rpc(
                machine_id, "command/exec", {"command": ["git", *arguments], "cwd": cwd}
            )

        tracked, untracked = await asyncio.gather(
            git(
                [
                    "diff",
                    "--no-textconv",
                    "--no-ext-diff",
                    "--submodule=short",
                    "--ignore-submodules=dirty",
                    "--no-color",
                ]
            ),
            git(["ls-files", "--others", "--exclude-standard"]),
        )
        if tracked["exitCode"]:
            raise NexusError(tracked["stderr"], status_code=400)
        additions = await asyncio.gather(
            *(
                git(
                    [
                        "diff",
                        "--no-index",
                        "--no-textconv",
                        "--no-ext-diff",
                        "--no-color",
                        "--",
                        "/dev/null",
                        path,
                    ]
                )
                for path in untracked["stdout"].splitlines()
            )
        )
        return {
            "diff": "\n".join(result["stdout"] for result in [tracked, *additions]),
            "exitCode": 0,
        }

    @app.post("/api/machines/{machine_id}/threads/{thread_id}/messages")
    async def send_message(machine_id: str, thread_id: str, body: dict = Body(...)):
        return await service.send_message(machine_id, thread_id, body)

    @app.post("/api/machines/{machine_id}/threads/{thread_id}/messages/{item_id}/edit")
    async def edit_message(machine_id: str, thread_id: str, item_id: str, body: dict = Body(...)):
        return await service.edit_message(machine_id, thread_id, item_id, body)

    @app.post("/api/machines/{machine_id}/threads/{thread_id}/messages/{item_id}/regenerate")
    async def regenerate_message(
        machine_id: str, thread_id: str, item_id: str, body: dict = Body(...)
    ):
        return await service.regenerate_message(machine_id, thread_id, item_id, body)

    @app.post("/api/machines/{machine_id}/threads/{thread_id}/turns/{turn_id}/regenerate")
    async def regenerate_turn(
        machine_id: str, thread_id: str, turn_id: str, body: dict = Body(default={})
    ):
        return await service.regenerate_turn(machine_id, thread_id, turn_id, body)

    @app.post("/api/machines/{machine_id}/threads/{thread_id}/resume")
    async def resume_turn(
        machine_id: str, thread_id: str, turn_id: str = Body(..., embed=True, alias="turnId")
    ):
        return await service.resume_turn(machine_id, thread_id, turn_id)

    @app.post("/api/machines/{machine_id}/threads/{thread_id}/fork", status_code=201)
    async def fork_thread(machine_id: str, thread_id: str, body: dict = Body(default={})):
        result = await service.fork_thread(machine_id, thread_id, {**body, "excludeTurns": True})
        await service.add_project(machine_id, result["thread"]["cwd"])
        return {**result, "machineId": machine_id}

    @app.get("/api/machines/{machine_id}/threads/{thread_id}/sides")
    async def side_conversations(machine_id: str, thread_id: str):
        return await service.sides.list(machine_id, thread_id)

    @app.post("/api/machines/{machine_id}/threads/{thread_id}/sides", status_code=201)
    async def create_side_conversation(machine_id: str, thread_id: str):
        return await service.sides.create(machine_id, thread_id)

    @app.delete("/api/machines/{machine_id}/threads/{thread_id}/sides/{side_id}")
    async def delete_side_conversation(machine_id: str, thread_id: str, side_id: str):
        return await service.sides.delete(machine_id, thread_id, side_id)

    @app.post("/api/machines/{machine_id}/threads/{thread_id}/interrupt")
    async def interrupt_turn(machine_id: str, thread_id: str, body: dict = Body(default={})):
        return await service.interrupt(machine_id, thread_id, body.get("turnId"))

    @app.post("/api/machines/{machine_id}/threads/{thread_id}/archive")
    async def archive_thread(
        machine_id: str,
        thread_id: str,
        discard_empty: bool = Body(default=False, embed=True, alias="discardEmpty"),
    ):
        return await service.archive_thread(machine_id, thread_id, discard_empty=discard_empty)

    @app.post("/api/machines/{machine_id}/threads/{thread_id}/unarchive")
    async def unarchive_thread(machine_id: str, thread_id: str):
        return await service.rpc(machine_id, "thread/unarchive", {"threadId": thread_id})

    @app.post("/api/machines/{machine_id}/threads/{thread_id}/rename")
    async def rename_thread(machine_id: str, thread_id: str, body: dict = Body(...)):
        return await service.rpc(
            machine_id, "thread/name/set", {"threadId": thread_id, "name": body["name"]}
        )

    @app.get("/api/machines/{machine_id}/threads/{thread_id}/background-tasks")
    async def background_tasks(
        machine_id: str, thread_id: str, cursor: str | None = None, limit: int = 50
    ):
        params = {"threadId": thread_id, "limit": limit}
        if cursor:
            params["cursor"] = cursor
        return await service.rpc(machine_id, "thread/backgroundTerminals/list", params)

    @app.post(
        "/api/machines/{machine_id}/threads/{thread_id}/background-tasks/{process_id}/terminate"
    )
    async def terminate_task(machine_id: str, thread_id: str, process_id: str):
        return await service.rpc(
            machine_id,
            "thread/backgroundTerminals/terminate",
            {"threadId": thread_id, "processId": process_id},
        )

    @app.post("/api/machines/{machine_id}/threads/{thread_id}/background-tasks/clean")
    async def clean_tasks(machine_id: str, thread_id: str):
        return await service.rpc(
            machine_id, "thread/backgroundTerminals/clean", {"threadId": thread_id}
        )

    @app.get("/api/requests")
    async def requests(machineId: str | None = None, threadId: str | None = None):
        return {"data": await service.get_requests(machineId, threadId)}

    @app.post("/api/requests/{request_id}/respond")
    async def respond_request(request_id: str, body: dict = Body(...)):
        return await service.respond_request(request_id, body["result"])

    models_cache: dict[str, tuple[float, dict]] = {}
    models_inflight: dict[str, asyncio.Task] = {}
    models_fresh_ttl = 300.0
    models_stale_ttl = 3600.0

    def _refresh_models_task(machine_id: str) -> asyncio.Task:
        task = models_inflight.get(machine_id)
        if task is not None and not task.done():
            return task

        async def fetch() -> dict:
            if host := service.agy.hosts.get(machine_id):
                base, extra = await asyncio.gather(
                    service.rpc(machine_id, "model/list", {}),
                    host.presets(),
                )
                result = {**base, "data": [*base["data"], *extra]}
            else:
                result = await service.rpc(machine_id, "model/list", {})
            models_cache[machine_id] = (time.monotonic(), result)
            return result

        task = asyncio.create_task(fetch())
        models_inflight[machine_id] = task
        task.add_done_callback(
            lambda done: (
                models_inflight.pop(machine_id, None)
                if models_inflight.get(machine_id) is done
                else None
            )
        )
        return task

    @app.get("/api/machines/{machine_id}/models")
    async def models(machine_id: str):
        now = time.monotonic()
        cached = models_cache.get(machine_id)
        if cached:
            age = now - cached[0]
            if age < models_fresh_ttl:
                return cached[1]
            if age < models_stale_ttl:
                task = _refresh_models_task(machine_id)
                task.add_done_callback(
                    lambda done: done.exception() if not done.cancelled() else None
                )
                return cached[1]
        return await _refresh_models_task(machine_id)

    @app.post("/api/machines/{machine_id}/rpc")
    async def rpc(machine_id: str, body: dict = Body(...)):
        return {"result": await service.rpc(machine_id, body["method"], body.get("params", {}))}

    @app.get("/api/events")
    async def events(
        request: Request,
        machineId: str | None = None,
        threadId: str | None = None,
        after: int | None = None,
        epoch: str | None = None,
        scoped: bool = False,
        view: list[str] = Query(default=[]),
    ):
        last_id = request.headers.get("last-event-id")
        if last_id:
            if ":" in last_id:
                epoch, last_id = last_id.rsplit(":", 1)
            after = int(last_id)
        views = set()
        for reference in view:
            host, separator, thread = reference.partition("/")
            if not separator or not thread:
                raise NexusError("view 格式应为 machineId/threadId")
            service.machine(host)
            views.add((host, thread))

        async def stream():
            started = time.monotonic()
            sent = 0
            reason = "closed"
            connection_id = request.scope.get("nexus_request_id", "")
            cursor = (
                service.events.cursor()
                if after is None
                else {"epoch": epoch or service.events.epoch, "id": after}
            )
            iterator = service.events.subscribe(
                after=cursor["id"],
                machine_id=machineId,
                thread_id=threadId,
                epoch=cursor["epoch"],
                views=views if (scoped or views) else None,
            )
            pending = asyncio.create_task(anext(iterator))
            with service.view_threads(views):
                try:
                    logger.info(
                        "SSE opened id=%s views=%d after=%s", connection_id, len(views), after
                    )
                    yield ": connected\n\n"
                    yield (
                        f"id: {cursor['epoch']}:{cursor['id']}\nevent: cursor\n"
                        f"data: {json.dumps(cursor)}\n\n"
                    )
                    while True:
                        ready, _ = await asyncio.wait({pending}, timeout=15)
                        if not ready:
                            yield ": keepalive\nevent: heartbeat\ndata: {}\n\n"
                            continue
                        try:
                            event = pending.result()
                        except StopAsyncIteration:
                            return
                        yield (
                            f"id: {event['epoch']}:{event['id']}\nevent: nexus\n"
                            f"data: {json.dumps(event, ensure_ascii=False)}\n\n"
                        )
                        sent += 1
                        pending = asyncio.create_task(anext(iterator))
                except asyncio.CancelledError:
                    reason = "disconnected"
                    raise
                finally:
                    pending.cancel()
                    with suppress(asyncio.CancelledError, StopAsyncIteration):
                        await pending
                    await iterator.aclose()
                    logger.info(
                        "SSE closed id=%s seconds=%.3f events=%d reason=%s",
                        connection_id,
                        time.monotonic() - started,
                        sent,
                        reason,
                    )

        return StreamingResponse(
            stream(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    static_dir = static_dir or Path(__file__).parent / "static"
    assets = FrontendAssets(static_dir)
    app.state.assets = assets

    @app.api_route("/manifest.webmanifest", methods=["GET", "HEAD"], include_in_schema=False)
    def manifest(request: Request):
        return assets.serve_entry(
            request, "manifest.webmanifest", media_type="application/manifest+json; charset=utf-8"
        )

    @app.api_route("/sw.js", methods=["GET", "HEAD"], include_in_schema=False)
    def service_worker(request: Request):
        return assets.serve_entry(request, "sw.js", media_type="text/javascript; charset=utf-8")

    @app.api_route("/offline.html", methods=["GET", "HEAD"], include_in_schema=False)
    def offline(request: Request):
        return assets.serve_entry(request, "offline.html")

    @app.api_route("/static/{path:path}", methods=["GET", "HEAD"], include_in_schema=False)
    def static_asset(request: Request, path: str):
        return assets.serve_static(request, path)

    @app.api_route("/", methods=["GET", "HEAD"], include_in_schema=False)
    async def index(request: Request):
        if tailscale_only and request.url.scheme == "http":
            origin = await asyncio.to_thread(https_url, request.scope["server"][1])
            if origin:
                target = f"{origin}/" + (f"?{request.url.query}" if request.url.query else "")
                return RedirectResponse(target, headers={"Cache-Control": "no-cache"})
        return await asyncio.to_thread(assets.serve_entry, request, "index.html")

    app.mount("/", mcp_app)
    return app
