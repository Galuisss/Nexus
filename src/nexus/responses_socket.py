"""Responses WebSocket continuation across tool-output projections."""

import asyncio
import json
from contextlib import aclosing

from starlette.responses import Response
from starlette.websockets import WebSocketDisconnect
from websockets.asyncio.client import connect
from websockets.exceptions import InvalidStatus, WebSocketException
from websockets.protocol import State

from .errors import NexusError
from .tool_context import encode

TERMINAL_EVENTS = {"response.completed", "response.failed", "response.incomplete", "error"}
TRANSPORT_ERRORS = (OSError, TimeoutError, WebSocketException)
HOP_HEADERS = {
    "host",
    "connection",
    "upgrade",
    "content-length",
    "content-encoding",
    "accept-encoding",
    "transfer-encoding",
    "sec-websocket-accept",
    "sec-websocket-key",
    "sec-websocket-version",
    "sec-websocket-extensions",
    "sec-websocket-protocol",
}


def response_boundary(event):
    return event["type"] == "response.completed" or (
        event["type"] == "response.incomplete"
        and event["response"].get("incomplete_details", {}).get("reason") == "interrupted"
    )


class ResponsesSocket:
    def __init__(self, context, url, headers):
        self.context = context
        self.url = url.replace("https://", "wss://", 1).replace("http://", "ws://", 1)
        self.headers = {k: v for k, v in headers.items() if k.lower() not in HOP_HEADERS}
        self.socket = None
        self.previous = None
        self.reader = None
        self.events = None
        self.on_control = None

    async def open(self):
        self.socket = await connect(
            self.url,
            additional_headers=self.headers,
            max_size=None,
            compression=None,
            open_timeout=30,
            close_timeout=2,
        )
        self.previous = None
        self.events = asyncio.Queue(maxsize=16)
        self.reader = asyncio.create_task(self.read_events(self.socket, self.events))

    async def read_events(self, socket, events):
        try:
            while True:
                event = json.loads(await socket.recv())
                if event["type"].startswith("response.interrupt.") and self.on_control:
                    await self.on_control(event)
                else:
                    await events.put(event)
        except Exception as error:
            await events.put(error)

    async def interrupt(self, payload):
        await self.socket.send(encode(payload))

    async def close(self):
        self.previous = None
        if self.reader is not None:
            self.reader.cancel()
            await asyncio.gather(self.reader, return_exceptions=True)
            self.reader = None
        if self.socket is not None:
            await self.socket.close()
            self.socket = None

    async def stream(self, state, payload, turn_id, kind="responses"):
        if self.socket is None or self.socket.state != State.OPEN:
            await self.close()
            await self.open()
        properties = {
            k: v
            for k, v in payload.items()
            if k not in {"input", "previous_response_id", "type", "generate", "client_metadata"}
        }
        request = {**payload, "type": "response.create"}
        request.pop("previous_response_id", None)
        previous = self.previous
        if (
            previous
            and previous["token"] == state["token"]
            and previous["properties"] == properties
            and payload["input"][: len(previous["input"])] == previous["input"]
        ):
            request["previous_response_id"] = previous["id"]
            request["input"] = payload["input"][len(previous["input"]) :]
        self.previous = None
        # An expired connection-local response is retried once with the canonical input.
        for attempt in range(2):
            body = encode(request)
            completed = False
            outputs = {}
            with self.context.track_request(
                state,
                turn_id,
                kind + ".websocket",
                payload.get("model"),
                len(body.encode()),
                len(body.encode()),
            ) as record:
                try:
                    await self.socket.send(body)
                    while True:
                        async with asyncio.timeout(600):
                            event = await self.events.get()
                        if isinstance(event, Exception):
                            raise event
                        event_type = event["type"]
                        if (
                            event_type == "error"
                            and attempt == 0
                            and request.get("previous_response_id")
                            and event.get("error", {}).get("code") == "previous_response_not_found"
                        ):
                            record["status_code"] = event.get("status", 400)
                            record["error"] = "previous_response_not_found"
                            request = {**payload, "type": "response.create"}
                            request.pop("previous_response_id", None)
                            completed = True
                            break
                        if event_type == "response.output_item.done":
                            outputs[event["output_index"]] = event["item"]
                        if response_boundary(event):
                            response = event["response"]
                            output = [outputs[i] for i in sorted(outputs)] or response.get(
                                "output", []
                            )
                            if response.get("id"):
                                self.previous = {
                                    "id": response["id"],
                                    "token": state["token"],
                                    "properties": properties,
                                    "input": payload["input"] + output,
                                }
                        if event_type in TERMINAL_EVENTS:
                            completed = True
                            record["status_code"] = event.get("status", 200)
                            if not response_boundary(event):
                                record["error"] = event.get("error", {}).get("code") or event_type
                        yield event
                        if completed:
                            return
                finally:
                    if not completed:
                        await self.close()


async def proxy_websocket(context, websocket, token, path):
    try:
        route, meta, suffix, url = await context.proxy_route(token, path, websocket)
    except NexusError as error:
        await websocket.send_denial_response(Response(status_code=error.status_code))
        return
    if suffix != "responses":
        await websocket.send_denial_response(Response(status_code=426))
        return
    connection = ResponsesSocket(context, url, websocket.headers)
    try:
        await connection.open()
    except InvalidStatus as error:
        await websocket.send_denial_response(
            Response(
                bytes(error.response.body),
                status_code=error.response.status_code,
                headers={
                    k: v
                    for k, v in error.response.headers.raw_items()
                    if k.lower() not in HOP_HEADERS
                },
            )
        )
        return
    except TRANSPORT_ERRORS:
        await websocket.send_denial_response(Response(status_code=502))
        return
    headers = [
        (k.encode(), v.encode())
        for k, v in connection.socket.response.headers.raw_items()
        if k.lower().startswith("x-")
    ]
    await websocket.accept(headers=headers)
    connection.on_control = websocket.send_json
    queue = asyncio.Queue()

    async def receive():
        async for payload in websocket.iter_json():
            if payload.get("type") == "response.interrupt":
                await connection.interrupt(payload)
            else:
                await queue.put(payload)

    async def serve():
        raw_input, response_id = [], None
        while True:
            payload = await queue.get()
            if payload.get("type") != "response.create":
                await websocket.send_json(
                    {
                        "type": "error",
                        "status": 400,
                        "error": {
                            "code": "invalid_request_error",
                            "message": "Expected response.create",
                        },
                    }
                )
                continue
            if payload.get("previous_response_id"):
                if payload["previous_response_id"] != response_id:
                    await websocket.send_json(
                        {
                            "type": "error",
                            "status": 400,
                            "error": {
                                "code": "previous_response_not_found",
                                "message": "Send the full input context",
                            },
                        }
                    )
                    continue
                payload = {**payload, "input": raw_input + payload.get("input", [])}
            state, turn_id = context.request_state(route, meta, payload)
            raw = payload.get("input", [])
            try:
                async with context.serving_locks[state["token"]]:
                    prepared, candidates = context.prepare_input(state, payload, turn_id)
                    if candidates and context.by_token(state["token"])["compact"]:
                        prepared = await context.compact(
                            state, prepared, candidates, {}, url, turn_id, connection
                        )
                    for item in prepared["input"]:
                        context.service.context_records.record_item(state["machine"], item)
                outputs = {}
                async with aclosing(connection.stream(state, prepared, turn_id)) as events:
                    async for event in events:
                        context.observe_output(state, event, turn_id)
                        if event["type"] == "response.created":
                            if model := payload.get("model"):
                                context.service.sessions.remember_prefill_model(
                                    (state["machine"], state["thread"]), model
                                )
                            await context.upstream_changed(state, turn_id)
                        if event["type"] == "response.output_item.done":
                            outputs[event["output_index"]] = event["item"]
                        if response_boundary(event):
                            response_id = event["response"]["id"]
                            output = [outputs[i] for i in sorted(outputs)] or event["response"].get(
                                "output", []
                            )
                            raw_input = raw + output
                        status = event.get("status", 500)
                        if event["type"] == "error" and (status == 429 or status >= 500):
                            await context.upstream_changed(
                                state,
                                turn_id,
                                {
                                    "statusCode": event.get("status", 502),
                                    "message": event.get("error", {}).get(
                                        "message", "Upstream error"
                                    ),
                                },
                            )
                        await websocket.send_json(event)
            except TRANSPORT_ERRORS as error:
                await connection.close()
                await context.upstream_changed(
                    state,
                    turn_id,
                    {
                        "statusCode": 502,
                        "message": type(error).__name__,
                    },
                )
                await websocket.send_json(
                    {
                        "type": "error",
                        "status": 502,
                        "error": {
                            "code": "upstream_connection_error",
                            "message": type(error).__name__,
                        },
                    }
                )

    tasks = [asyncio.create_task(receive()), asyncio.create_task(serve())]
    try:
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for task in done:
            task.result()
    except WebSocketDisconnect:
        pass
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await connection.close()
