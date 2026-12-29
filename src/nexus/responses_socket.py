"""Responses WebSocket continuation across tool-output projections."""

import asyncio
import hashlib
import json
import logging
import os
import tempfile
from contextlib import AsyncExitStack, aclosing
from pathlib import Path
from time import monotonic

import anyio
from starlette.responses import Response
from starlette.websockets import WebSocketDisconnect
from websockets.asyncio.client import connect
from websockets.exceptions import InvalidStatus, WebSocketException
from websockets.protocol import State

from .errors import NexusError
from .tool_context import UpstreamStreamingResponse, encode, is_passthrough_meta

logger = logging.getLogger(__name__)
RESPONSE_TERMINAL_EVENTS = {"response.completed", "response.failed", "response.incomplete"}
TERMINAL_EVENTS = RESPONSE_TERMINAL_EVENTS | {"error"}
TRANSPORT_ERRORS = (OSError, TimeoutError, WebSocketException)
INTERRUPT_TIMEOUT = 10
POST_ERROR_TIMEOUT = 5
MAX_CONNECTION_AGE = 45 * 60
REPLAY_SPOOL_BYTES = 2 * 1024 * 1024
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


def continuation_item(item):
    # Codex removes output IDs, stamps local metadata and omits null fields on replay.
    ignored = {"metadata", "internal_chat_message_metadata_passthrough"}
    if item.get("type") != "item_reference":
        ignored.add("id")
    item = {k: v for k, v in item.items() if k not in ignored and v is not None}
    if item.get("type") == "reasoning":
        item.pop("status", None)
        if not item.get("content"):
            item.pop("content", None)
    return item


def _value_digest(value) -> bytes:
    encoded = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode(
        "utf-8"
    )
    return hashlib.blake2b(encoded, digest_size=16).digest()


def _continuation_digest(item: dict) -> tuple[str | None, bytes]:
    normalized = continuation_item(item)
    return normalized.get("type"), _value_digest(normalized)


class _ReplayHistory:
    """Store raw websocket replay input, spooling large histories to disk."""

    def __init__(self, directory: Path | None = None):
        self._directory = directory
        self._items: list[dict] | None = []
        self._size = 0
        self._file = None

    def _spool(self) -> None:
        if self._file is not None:
            return
        if self._directory is not None:
            self._directory.mkdir(parents=True, exist_ok=True)
        self._file = tempfile.TemporaryFile(
            mode="w+b",
            dir=str(self._directory) if self._directory is not None else None,
            prefix="nexus-replay-",
            suffix=".jsonl",
        )
        for item in self._items or ():
            self._file.write((encode(item) + "\n").encode("utf-8"))
        self._items = None

    def replace(self, items: list[dict]) -> None:
        self.close()
        self._items = []
        self._size = 0
        self.extend(items)

    def extend(self, items: list[dict]) -> None:
        if not items:
            return
        if self._file is not None:
            for item in items:
                line = (encode(item) + "\n").encode("utf-8")
                self._file.write(line)
                self._size += len(line)
            return
        assert self._items is not None
        encoded_lines = [(encode(item) + "\n").encode("utf-8") for item in items]
        added = sum(len(line) for line in encoded_lines)
        if self._size + added > REPLAY_SPOOL_BYTES:
            self._spool()
            for line in encoded_lines:
                self._file.write(line)
            self._size += added
            return
        self._items.extend(items)
        self._size += added

    def load(self) -> list[dict]:
        if self._file is None:
            return list(self._items or ())
        self._file.flush()
        self._file.seek(0)
        loaded = [json.loads(line) for line in self._file if line.strip()]
        self._file.seek(0, os.SEEK_END)
        return loaded

    def close(self) -> None:
        if self._file is not None:
            self._file.close()
            self._file = None
        self._items = []
        self._size = 0


class ResponsesSocket:
    def __init__(self, context, url, headers, *, recover_on_cancel=False):
        self.context = context
        self.url = url.replace("https://", "wss://", 1).replace("http://", "ws://", 1)
        self.headers = {k: v for k, v in headers.items() if k.lower() not in HOP_HEADERS}
        self.socket = None
        self.opened_at = None
        self.previous = None
        self.reader = None
        self.events = None
        self.on_control = None
        self.idle_close = None
        self.recover_on_cancel = recover_on_cancel

    def expired(self):
        return self.opened_at is not None and monotonic() - self.opened_at >= MAX_CONNECTION_AGE

    async def open(self):
        self.socket = await connect(
            self.url,
            additional_headers=self.headers,
            max_size=None,
            compression=None,
            open_timeout=30,
            close_timeout=2,
        )
        self.opened_at = monotonic()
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
        if self.socket is not None:
            await self.socket.send(encode(payload))

    async def close(self):
        with anyio.CancelScope(shield=True):
            if self.idle_close is not None:
                self.idle_close.cancel()
                self.idle_close = None
            self.opened_at = None
            self.previous = None
            if self.reader is not None:
                self.reader.cancel()
                await asyncio.gather(self.reader, return_exceptions=True)
                self.reader = None
            if self.socket is not None:
                await self.socket.close()
                self.socket = None

    async def finish_interruption(self, state, turn_id, response_id, observe):
        with anyio.CancelScope(shield=True):
            try:
                async with asyncio.timeout(INTERRUPT_TIMEOUT):
                    sent = False
                    terminal = False
                    acknowledged = False
                    while True:
                        if response_id and not sent and not terminal:
                            await self.interrupt(
                                {
                                    "type": "response.interrupt",
                                    "response_id": response_id,
                                    "mode": "discard_partial_items",
                                }
                            )
                            sent = True
                        event = await self.events.get()
                        if isinstance(event, Exception):
                            raise event
                        observe(event)
                        if event["type"] == "response.created":
                            response_id = event["response"]["id"]
                        if event["type"] in {
                            "response.interrupt.accepted",
                            "response.interrupt.failed",
                        }:
                            acknowledged = event.get("response_id") == response_id
                            if (
                                event.get("error", {}).get("code") == "interrupt_not_supported"
                                and not terminal
                            ):
                                logger.info(
                                    "Responses cancellation reset %s turn=%s reason=interrupt_not_supported",
                                    state["thread"],
                                    turn_id,
                                )
                                await self.close()
                                return
                        if event["type"] in TERMINAL_EVENTS:
                            if not response_boundary(event):
                                raise RuntimeError(
                                    "Upstream interruption did not retain a response"
                                )
                            terminal = True
                        if terminal and (acknowledged or not sent):
                            logger.info(
                                "Responses cancellation recovered %s turn=%s response=%s",
                                state["thread"],
                                turn_id,
                                response_id,
                            )
                            return
            except Exception as error:
                logger.warning(
                    "Responses cancellation reset %s turn=%s reason=%s",
                    state["thread"],
                    turn_id,
                    type(error).__name__,
                )
                await self.close()

    async def stream(
        self,
        state,
        payload,
        turn_id,
        kind="responses",
        *,
        incremental_from=None,
        full_input_loader=None,
    ):
        rotated = False
        if self.socket is None or self.socket.state != State.OPEN or self.expired():
            if self.expired():
                logger.info(
                    "Responses rotate %s turn=%s age=%.0fs",
                    state["thread"],
                    turn_id,
                    monotonic() - self.opened_at,
                )
            await self.close()
            await self.open()
            rotated = True
        property_digests = {
            k: _value_digest(v)
            for k, v in payload.items()
            if k
            not in {
                "input",
                "previous_response_id",
                "type",
                "generate",
                "client_metadata",
                "stream",
            }
        }
        model = payload.get("model")
        full_template = {**payload, "type": "response.create"}
        full_template.pop("stream", None)
        full_template.pop("previous_response_id", None)
        previous = self.previous
        if incremental_from is not None:
            if (
                not rotated
                and previous
                and previous["id"] == incremental_from
                and previous["token"] == state["token"]
                and previous["properties"] == property_digests
            ):
                delta_items = payload["input"]
                baseline_digests = previous["input"] + [
                    _continuation_digest(item) for item in delta_items
                ]
                request = {
                    **full_template,
                    "previous_response_id": previous["id"],
                    "input": delta_items,
                }
                full_request = None
            else:
                full_input = full_input_loader()
                baseline_digests = [_continuation_digest(item) for item in full_input]
                full_request = {**full_template, "input": full_input}
                request = full_request
        else:
            full_request = full_template
            request = full_request
            baseline_digests = [_continuation_digest(item) for item in payload["input"]]
            if (
                previous
                and previous["token"] == state["token"]
                and previous["properties"] == property_digests
                and len(baseline_digests) >= len(previous["input"])
                and baseline_digests[: len(previous["input"])] == previous["input"]
            ):
                request = {
                    **full_request,
                    "previous_response_id": previous["id"],
                    "input": payload["input"][len(previous["input"]) :],
                }
            elif previous:
                changed = property_digests.keys() | previous["properties"].keys()
                changed = [
                    k for k in changed if property_digests.get(k) != previous["properties"].get(k)
                ]
                if changed:
                    logger.info("Responses baseline %s: settings %s", state["thread"], changed)
                else:
                    for index, (old, new) in enumerate(zip(previous["input"], baseline_digests)):
                        if old != new:
                            logger.info(
                                "Responses baseline %s: item %d %s changed",
                                state["thread"],
                                index,
                                old[0],
                            )
                            break
        payload = None
        self.previous = None
        # Retry a rejected continuation on a fresh connection with the full input.
        for attempt in range(2):
            body = encode(request)
            body_size = len(body.encode("utf-8"))
            has_previous_response_id = bool(request.get("previous_response_id"))
            completed = False
            reset_socket = False
            seen_error = False
            cancelled = False
            emitted_event = False
            response_id = None
            outputs = {}
            async with self.context.track_request(
                state,
                turn_id,
                kind + ".websocket",
                model,
                body_size,
                body_size,
            ) as record:

                def observe(event):
                    nonlocal response_id
                    event_type = event["type"]
                    if event_type == "response.created":
                        response_id = event["response"]["id"]
                    if event_type == "response.output_item.done":
                        outputs[event["output_index"]] = event["item"]
                    if response_boundary(event):
                        response = event["response"]
                        if event_type == "response.incomplete" and "output" in response:
                            output = response["output"]
                        else:
                            output = [outputs[i] for i in sorted(outputs)] or response.get(
                                "output", []
                            )
                        if response.get("id"):
                            self.previous = {
                                "id": response["id"],
                                "token": state["token"],
                                "properties": property_digests,
                                "input": baseline_digests
                                + [_continuation_digest(item) for item in output],
                            }
                    if event_type in TERMINAL_EVENTS:
                        if response_boundary(event):
                            record["status_code"] = event.get("status", 200)
                        else:
                            error = (event.get("response") or event).get("error") or {}
                            status = event.get("status", event.get("status_code"))
                            if status is not None or record.get("status_code") is None:
                                record["status_code"] = status
                            record["error"] = error.get("code") or record.get("error") or event_type
                            if event_type in {"error", "response.failed"}:
                                logger.warning(
                                    "Responses upstream %s %s turn=%s status=%s code=%s type=%s message=%s",
                                    event_type,
                                    state["thread"],
                                    turn_id,
                                    status,
                                    error.get("code"),
                                    error.get("type"),
                                    error.get("message"),
                                )

                try:
                    await self.socket.send(body)
                    body = None
                    while True:
                        timeout = POST_ERROR_TIMEOUT if seen_error else 600
                        try:
                            async with asyncio.timeout(timeout):
                                event = await self.events.get()
                        except TimeoutError:
                            if seen_error:
                                completed = True
                                reset_socket = True
                                return
                            raise
                        if isinstance(event, Exception):
                            if seen_error and isinstance(event, WebSocketException):
                                completed = True
                                reset_socket = True
                                return
                            raise event
                        event_type = event["type"]
                        error_code = (
                            event.get("error", {}).get("code") if event_type == "error" else None
                        )
                        if (
                            event_type == "error"
                            and attempt == 0
                            and not emitted_event
                            and (
                                (
                                    error_code == "previous_response_not_found"
                                    and has_previous_response_id
                                )
                                or error_code == "websocket_connection_limit_reached"
                            )
                        ):
                            record["status_code"] = event.get("status", 400)
                            record["error"] = error_code
                            logger.info(
                                "Responses retry %s turn=%s code=%s",
                                state["thread"],
                                turn_id,
                                error_code,
                            )
                            if full_request is None and full_input_loader is not None:
                                full_input = full_input_loader()
                                baseline_digests = [
                                    _continuation_digest(item) for item in full_input
                                ]
                                full_request = {**full_template, "input": full_input}
                            request = full_request
                            completed = True
                            break
                        observe(event)
                        if event_type in RESPONSE_TERMINAL_EVENTS:
                            completed = True
                            if event_type == "response.failed":
                                reset_socket = True
                        elif event_type == "error":
                            reset_socket = True
                            if response_id is None:
                                completed = True
                            else:
                                seen_error = True
                        if not emitted_event:
                            emitted_event = True
                            request = None
                            full_request = None
                            full_template = None
                        yield event
                        if completed:
                            return
                except (asyncio.CancelledError, GeneratorExit):
                    cancelled = True
                    raise
                finally:
                    if not completed:
                        if cancelled and self.recover_on_cancel and not seen_error:
                            await self.finish_interruption(state, turn_id, response_id, observe)
                        else:
                            await self.close()
                    elif reset_socket:
                        await self.close()
            await self.close()
            await self.open()


async def proxy_http(context, request, state, payload, url, turn_id, route=None):
    token = state["token"]
    cleanup = AsyncExitStack()
    handed_off = False
    try:
        await cleanup.enter_async_context(context.serving_locks[token])
        if await request.is_disconnected():
            return Response(status_code=499)
        headers = dict(request.headers)
        beta = headers.get("openai-beta", "")
        if "responses_websockets=" not in beta:
            headers["openai-beta"] = (
                beta + "," if beta else ""
            ) + "responses_websockets=2026-02-06"
        candidate = ResponsesSocket(context, url, headers, recover_on_cancel=True)
        connection = context.response_sockets.get(token)
        # Per-request tracing and turn state travel in response.create metadata.
        transient_headers = {
            "x-request-id",
            "x-client-request-id",
            "traceparent",
            "tracestate",
            "x-codex-turn-metadata",
            "x-codex-turn-state",
        }

        def identity(headers):
            return {k: v for k, v in headers.items() if k not in transient_headers}

        if connection and (
            connection.url != candidate.url
            or identity(connection.headers) != identity(candidate.headers)
        ):
            keys = connection.headers.keys() | candidate.headers.keys()
            changed = [
                k
                for k in keys
                if k not in transient_headers
                and connection.headers.get(k) != candidate.headers.get(k)
            ]
            logger.info("Responses reconnect %s: headers %s", state["thread"], changed)
            await connection.close()
            connection = None
        if connection is None:
            connection = candidate
            context.response_sockets[token] = connection
        if connection.idle_close is not None:
            connection.idle_close.cancel()
            connection.idle_close = None
        connection.headers = candidate.headers

        async def release():
            if connection.socket is None:
                context.response_sockets.pop(token, None)
                return

            def expire():
                context.response_sockets.pop(token, None)
                asyncio.create_task(connection.close())

            connection.idle_close = asyncio.get_running_loop().call_later(300, expire)

        cleanup.push_async_callback(release)
        try:
            if (
                connection.socket is None
                or connection.socket.state != State.OPEN
                or connection.expired()
            ):
                if connection.expired():
                    logger.info(
                        "Responses rotate %s turn=%s age=%.0fs",
                        state["thread"],
                        turn_id,
                        monotonic() - connection.opened_at,
                    )
                await connection.close()
                await context.while_connected(request, connection.open())
                if connection.socket is None or await request.is_disconnected():
                    await connection.close()
                    return Response(status_code=499)
        except TRANSPORT_ERRORS:
            await connection.close()
            return None
        metadata = {k: v for k, v in request.headers.items() if k in transient_headers}
        enriched = {
            **payload,
            "client_metadata": {**metadata, **payload.get("client_metadata", {})},
        }
        if hasattr(context, "prepare_payload"):
            prepared = await context.database.run(
                lambda: context.prepare_payload(
                    state,
                    enriched,
                    turn_id,
                    route=route,
                    headers=request.headers,
                )
            )
        else:
            prepared = await context.database.run(context.prepare_input, state, enriched, turn_id)
        records = context.service.context_records
        if hasattr(records, "enqueue_items"):
            records.enqueue_items(state["machine"], prepared["input"])
        else:
            await context.database.run(records.record_items, state["machine"], prepared["input"])
        prepared_model = prepared.get("model")
        events = await cleanup.enter_async_context(
            aclosing(connection.stream(state, prepared, turn_id))
        )
        payload = None
        enriched = None
        prepared = None
        try:
            first = await context.while_connected(request, anext(events))
        except TRANSPORT_ERRORS as error:
            await connection.close()
            await context.upstream_changed(
                state, turn_id, {"statusCode": 502, "message": type(error).__name__}
            )
            raise NexusError(
                "上游连接失败（{0}）", status_code=502, values=(type(error).__name__,)
            ) from error
        if first is None:
            return Response(status_code=499)

        async def observe(event):
            await context.observe_event(state, event, turn_id)
            if event["type"] == "response.created":
                if prepared_model:
                    await context.service.sessions.remember_model(
                        (state["machine"], state["thread"]), prepared_model
                    )
                await context.upstream_changed(state, turn_id)

        await observe(first)
        if first["type"] == "error":
            return Response(
                encode({"error": first["error"]}),
                status_code=first.get("status", 502),
                media_type="application/json",
            )
        response_headers = {
            k: v
            for k, v in connection.socket.response.headers.raw_items()
            if k.lower().startswith("x-")
        }
        response_headers.update({"content-type": "text/event-stream", "x-accel-buffering": "no"})

        async def stream():
            try:
                yield ("data: " + encode(first) + "\n\n").encode()
                async for event in events:
                    await observe(event)
                    yield ("data: " + encode(event) + "\n\n").encode()
            except TRANSPORT_ERRORS as error:
                await context.upstream_changed(
                    state, turn_id, {"statusCode": 502, "message": type(error).__name__}
                )
                raise
            finally:
                with anyio.CancelScope(shield=True):
                    await cleanup.aclose()

        response = UpstreamStreamingResponse(stream(), headers=response_headers, cleanup=cleanup)
        handed_off = True
        return response
    finally:
        if not handed_off:
            with anyio.CancelScope(shield=True):
                await cleanup.aclose()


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

    db_path = getattr(getattr(context, "database", None), "path", None)
    spool_dir = Path(db_path).parent / "tmp" if db_path is not None else None
    raw_history = _ReplayHistory(spool_dir)

    async def serve():
        response_id = None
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
            incoming_delta = None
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
                incoming_delta = payload.get("input", [])
            if hasattr(context, "prepare_payload"):
                state, turn_id = await context.database.run(
                    context.request_state, route, meta, payload, websocket.headers
                )
            else:
                state, turn_id = await context.database.run(
                    context.request_state, route, meta, payload
                )
            passthrough_delta = incoming_delta is not None and is_passthrough_meta(
                state.get("meta")
            )
            if incoming_delta is not None and not passthrough_delta:
                payload = {**payload, "input": raw_history.load() + incoming_delta}
            raw = None if incoming_delta is not None else payload.get("input", [])
            try:
                async with context.serving_locks[state["token"]]:
                    if hasattr(context, "prepare_payload"):
                        prepared = await context.database.run(
                            lambda: context.prepare_payload(
                                state,
                                payload,
                                turn_id,
                                route=route,
                                headers=websocket.headers,
                            )
                        )
                    else:
                        prepared = await context.database.run(
                            context.prepare_input, state, payload, turn_id
                        )
                    records = context.service.context_records
                    if hasattr(records, "enqueue_items"):
                        records.enqueue_items(state["machine"], prepared["input"])
                    else:
                        await context.database.run(
                            records.record_items, state["machine"], prepared["input"]
                        )
                prepared_model = prepared.get("model")
                stream_kwargs = {}
                if passthrough_delta:
                    delta_ref = incoming_delta
                    stream_kwargs = {
                        "incremental_from": response_id,
                        "full_input_loader": lambda: raw_history.load() + delta_ref,
                    }
                payload = None
                outputs = {}
                response_started = False
                response_ended = False
                async with aclosing(
                    connection.stream(state, prepared, turn_id, **stream_kwargs)
                ) as events:
                    prepared = None
                    async for event in events:
                        await context.observe_event(state, event, turn_id)
                        if event["type"] == "response.created":
                            response_started = True
                            if prepared_model:
                                await context.service.sessions.remember_model(
                                    (state["machine"], state["thread"]), prepared_model
                                )
                            await context.upstream_changed(state, turn_id)
                        if event["type"] in RESPONSE_TERMINAL_EVENTS:
                            response_ended = True
                        if event["type"] == "response.output_item.done":
                            outputs[event["output_index"]] = event["item"]
                        if response_boundary(event):
                            response_id = event["response"]["id"]
                            output = [outputs[i] for i in sorted(outputs)] or event["response"].get(
                                "output", []
                            )
                            if incoming_delta is not None:
                                raw_history.extend(incoming_delta + output)
                            else:
                                raw_history.replace((raw or []) + output)
                        await websocket.send_json(event)
                outputs = None
                raw = None
                incoming_delta = None
                if response_started and not response_ended:
                    break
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
        raw_history.close()
        await connection.close()
