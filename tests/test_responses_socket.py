import asyncio
import json
import unittest
from collections import defaultdict
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from starlette.websockets import WebSocket
from websockets.datastructures import Headers
from websockets.protocol import State

from nexus.responses_socket import proxy_websocket


class ResponsesInterruptTests(unittest.IsolatedAsyncioTestCase):
    async def check_interrupt(
        self, *, completed_first=False, late=False, acknowledgement="accepted", incomplete=False
    ):
        incoming, outgoing, upstream = asyncio.Queue(), asyncio.Queue(), asyncio.Queue()
        interrupted = asyncio.Event()
        requests = []

        async def send_upstream(body):
            payload = json.loads(body)
            requests.append(payload)
            if payload["type"] == "response.create":
                await upstream.put(
                    json.dumps(
                        {
                            "type": "response.created",
                            "response": {"id": "resp-1"},
                        }
                    )
                )
            else:
                interrupted.set()

        socket = SimpleNamespace(
            send=AsyncMock(side_effect=send_upstream),
            recv=upstream.get,
            close=AsyncMock(),
            state=State.OPEN,
            response=SimpleNamespace(headers=Headers()),
        )

        @asynccontextmanager
        async def track_request(*args):
            yield {}

        async def run(function, *args, **kwargs):
            return function(*args, **kwargs)

        state = {"token": "token", "machine": "local", "thread": "thread"}
        context = SimpleNamespace(
            database=SimpleNamespace(run=run),
            proxy_route=AsyncMock(
                return_value=(state, {}, "responses", "https://example/responses")
            ),
            request_state=Mock(return_value=(state, "turn")),
            serving_locks=defaultdict(asyncio.Lock),
            prepare_input=lambda state, payload, turn: payload,
            observe_event=AsyncMock(),
            upstream_changed=AsyncMock(),
            track_request=track_request,
            service=SimpleNamespace(
                context_records=SimpleNamespace(record_items=Mock()),
                sessions=SimpleNamespace(remember_model=AsyncMock()),
            ),
        )
        websocket = WebSocket(
            {"type": "websocket", "path": "/responses", "headers": [], "query_string": b""},
            receive=incoming.get,
            send=outgoing.put,
        )

        async def receive_event():
            message = await asyncio.wait_for(outgoing.get(), 1)
            self.assertEqual(message["type"], "websocket.send")
            return json.loads(message["text"])

        async def complete():
            event_type = "response.incomplete" if incomplete else "response.completed"
            await upstream.put(
                json.dumps(
                    {
                        "type": event_type,
                        "response": {
                            "id": "resp-1",
                            "output": [],
                            "incomplete_details": {"reason": "interrupted"} if incomplete else None,
                        },
                    }
                )
            )
            self.assertEqual((await receive_event())["type"], event_type)

        with patch("nexus.responses_socket.connect", AsyncMock(return_value=socket)):
            task = asyncio.create_task(proxy_websocket(context, websocket, "token", "responses"))
            await incoming.put({"type": "websocket.connect"})
            try:
                self.assertEqual(
                    (await asyncio.wait_for(outgoing.get(), 1))["type"], "websocket.accept"
                )
                payload = {
                    "type": "response.create",
                    "model": "test",
                    "input": [{"role": "user", "content": "old"}],
                }
                await incoming.put({"type": "websocket.receive", "text": json.dumps(payload)})
                self.assertEqual((await receive_event())["type"], "response.created")
                if late:
                    await complete()
                control = {
                    "type": "response.interrupt",
                    "response_id": "resp-1",
                    "mode": "discard_partial_items",
                }
                await incoming.put({"type": "websocket.receive", "text": json.dumps(control)})
                await asyncio.wait_for(interrupted.wait(), 1)
                self.assertEqual(requests[-1], control)
                if completed_first and not late:
                    await complete()
                ack = {"type": "response.interrupt." + acknowledgement, "response_id": "resp-1"}
                await upstream.put(json.dumps(ack))
                self.assertEqual(await receive_event(), ack)
                if not completed_first and not late:
                    await complete()
                delta = [{"role": "user", "content": "new"}]
                await incoming.put(
                    {
                        "type": "websocket.receive",
                        "text": json.dumps(
                            {
                                **payload,
                                "input": delta,
                                "previous_response_id": "resp-1",
                            }
                        ),
                    }
                )
                self.assertEqual((await receive_event())["type"], "response.created")
                self.assertEqual(requests[-1]["input"], delta)
                self.assertEqual(requests[-1]["previous_response_id"], "resp-1")
                await complete()
            finally:
                await incoming.put({"type": "websocket.disconnect", "code": 1000})
                await asyncio.wait_for(task, 1)
        socket.close.assert_awaited_once()

    async def test_interrupt_reaches_upstream_during_generation(self):
        await self.check_interrupt()

    async def test_interrupt_acknowledgement_can_follow_completion(self):
        await self.check_interrupt(completed_first=True)

    async def test_late_interrupt_is_forwarded_between_responses(self):
        await self.check_interrupt(late=True)

    async def test_rejected_interrupt_is_forwarded(self):
        await self.check_interrupt(acknowledgement="failed")

    async def test_interrupted_incomplete_response_keeps_continuation(self):
        await self.check_interrupt(incomplete=True)

    async def test_mid_response_error_forwards_following_response_failed_and_resets_upstream(self):
        incoming, outgoing = asyncio.Queue(), asyncio.Queue()
        first_upstream, second_upstream = asyncio.Queue(), asyncio.Queue()
        first_requests, second_requests = [], []

        async def send_first(body):
            payload = json.loads(body)
            first_requests.append(payload)
            await first_upstream.put(
                json.dumps({"type": "response.created", "response": {"id": "resp-1"}})
            )
            await first_upstream.put(
                json.dumps(
                    {
                        "type": "error",
                        "error": {"code": "invalid_request_error", "message": "Request blocked."},
                    }
                )
            )
            await first_upstream.put(
                json.dumps(
                    {
                        "type": "response.failed",
                        "response": {
                            "id": "resp-1",
                            "status": "failed",
                            "error": {
                                "code": "invalid_request_error",
                                "message": "Request blocked.",
                            },
                        },
                    }
                )
            )

        async def send_second(body):
            payload = json.loads(body)
            second_requests.append(payload)
            await second_upstream.put(
                json.dumps({"type": "response.created", "response": {"id": "resp-2"}})
            )
            await second_upstream.put(
                json.dumps(
                    {"type": "response.completed", "response": {"id": "resp-2", "output": []}}
                )
            )

        first_socket = SimpleNamespace(
            send=AsyncMock(side_effect=send_first),
            recv=first_upstream.get,
            close=AsyncMock(),
            state=State.OPEN,
            response=SimpleNamespace(headers=Headers()),
        )
        second_socket = SimpleNamespace(
            send=AsyncMock(side_effect=send_second),
            recv=second_upstream.get,
            close=AsyncMock(),
            state=State.OPEN,
            response=SimpleNamespace(headers=Headers()),
        )

        records = []

        @asynccontextmanager
        async def track_request(*args):
            record = {"status_code": None, "error": None}
            records.append(record)
            yield record

        async def run(function, *args, **kwargs):
            return function(*args, **kwargs)

        state = {"token": "token", "machine": "local", "thread": "thread"}
        context = SimpleNamespace(
            database=SimpleNamespace(run=run),
            proxy_route=AsyncMock(
                return_value=(state, {}, "responses", "https://example/responses")
            ),
            request_state=Mock(return_value=(state, "turn")),
            serving_locks=defaultdict(asyncio.Lock),
            prepare_input=lambda state, payload, turn: payload,
            observe_event=AsyncMock(),
            upstream_changed=AsyncMock(),
            track_request=track_request,
            service=SimpleNamespace(
                context_records=SimpleNamespace(record_items=Mock()),
                sessions=SimpleNamespace(remember_model=AsyncMock()),
            ),
        )
        websocket = WebSocket(
            {"type": "websocket", "path": "/responses", "headers": [], "query_string": b""},
            receive=incoming.get,
            send=outgoing.put,
        )

        async def receive_event():
            message = await asyncio.wait_for(outgoing.get(), 1)
            self.assertEqual(message["type"], "websocket.send")
            return json.loads(message["text"])

        with patch(
            "nexus.responses_socket.connect",
            AsyncMock(side_effect=[first_socket, second_socket]),
        ) as connect:
            task = asyncio.create_task(proxy_websocket(context, websocket, "token", "responses"))
            await incoming.put({"type": "websocket.connect"})
            try:
                self.assertEqual(
                    (await asyncio.wait_for(outgoing.get(), 1))["type"], "websocket.accept"
                )
                payload = {
                    "type": "response.create",
                    "model": "gpt-6.3-astra",
                    "input": [{"role": "user", "content": "hi"}],
                }
                await incoming.put({"type": "websocket.receive", "text": json.dumps(payload)})
                self.assertEqual((await receive_event())["type"], "response.created")
                self.assertEqual((await receive_event())["type"], "error")
                self.assertEqual((await receive_event())["type"], "response.failed")

                await incoming.put({"type": "websocket.receive", "text": json.dumps(payload)})
                self.assertEqual((await receive_event())["type"], "response.created")
                self.assertEqual((await receive_event())["type"], "response.completed")
                first_socket.close.assert_awaited_once()
                self.assertEqual(connect.await_count, 2)
            finally:
                await incoming.put({"type": "websocket.disconnect", "code": 1000})
                await asyncio.wait_for(task, 1)
        self.assertEqual(records[0]["error"], "invalid_request_error")
        self.assertEqual(records[1]["status_code"], 200)
        second_socket.close.assert_awaited_once()

    async def test_mid_response_error_without_response_failed_closes_websocket(self):
        incoming, outgoing, upstream = asyncio.Queue(), asyncio.Queue(), asyncio.Queue()

        async def send_upstream(body):
            await upstream.put(
                json.dumps({"type": "response.created", "response": {"id": "resp-1"}})
            )
            await upstream.put(
                json.dumps(
                    {
                        "type": "error",
                        "error": {"code": "invalid_request_error", "message": "Request blocked."},
                    }
                )
            )

        socket = SimpleNamespace(
            send=AsyncMock(side_effect=send_upstream),
            recv=upstream.get,
            close=AsyncMock(),
            state=State.OPEN,
            response=SimpleNamespace(headers=Headers()),
        )

        @asynccontextmanager
        async def track_request(*args):
            yield {"status_code": None, "error": None}

        async def run(function, *args, **kwargs):
            return function(*args, **kwargs)

        state = {"token": "token", "machine": "local", "thread": "thread"}
        context = SimpleNamespace(
            database=SimpleNamespace(run=run),
            proxy_route=AsyncMock(
                return_value=(state, {}, "responses", "https://example/responses")
            ),
            request_state=Mock(return_value=(state, "turn")),
            serving_locks=defaultdict(asyncio.Lock),
            prepare_input=lambda state, payload, turn: payload,
            observe_event=AsyncMock(),
            upstream_changed=AsyncMock(),
            track_request=track_request,
            service=SimpleNamespace(
                context_records=SimpleNamespace(record_items=Mock()),
                sessions=SimpleNamespace(remember_model=AsyncMock()),
            ),
        )
        websocket = WebSocket(
            {"type": "websocket", "path": "/responses", "headers": [], "query_string": b""},
            receive=incoming.get,
            send=outgoing.put,
        )

        async def receive_event():
            message = await asyncio.wait_for(outgoing.get(), 1)
            self.assertEqual(message["type"], "websocket.send")
            return json.loads(message["text"])

        with (
            patch("nexus.responses_socket.POST_ERROR_TIMEOUT", 0.05),
            patch("nexus.responses_socket.connect", AsyncMock(return_value=socket)),
        ):
            task = asyncio.create_task(proxy_websocket(context, websocket, "token", "responses"))
            await incoming.put({"type": "websocket.connect"})
            self.assertEqual(
                (await asyncio.wait_for(outgoing.get(), 1))["type"], "websocket.accept"
            )
            payload = {
                "type": "response.create",
                "model": "gpt-6.3-astra",
                "input": [{"role": "user", "content": "hi"}],
            }
            await incoming.put({"type": "websocket.receive", "text": json.dumps(payload)})
            self.assertEqual((await receive_event())["type"], "response.created")
            self.assertEqual((await receive_event())["type"], "error")
            await asyncio.wait_for(task, 1)
        socket.close.assert_awaited_once()

    async def test_proactively_rotates_upstream_websocket_before_connection_limit(self):
        incoming, outgoing = asyncio.Queue(), asyncio.Queue()
        first_upstream, second_upstream = asyncio.Queue(), asyncio.Queue()
        first_requests, second_requests = [], []
        now = 100.0

        async def send_first(body):
            payload = json.loads(body)
            first_requests.append(payload)
            await first_upstream.put(
                json.dumps({"type": "response.created", "response": {"id": "resp-1"}})
            )
            await first_upstream.put(
                json.dumps(
                    {
                        "type": "response.completed",
                        "response": {
                            "id": "resp-1",
                            "output": [{"role": "assistant", "content": "ok-1"}],
                        },
                    }
                )
            )

        async def send_second(body):
            payload = json.loads(body)
            second_requests.append(payload)
            response_id = f"resp-{len(second_requests) + 1}"
            await second_upstream.put(
                json.dumps({"type": "response.created", "response": {"id": response_id}})
            )
            await second_upstream.put(
                json.dumps(
                    {
                        "type": "response.completed",
                        "response": {"id": response_id, "output": []},
                    }
                )
            )

        first_socket = SimpleNamespace(
            send=AsyncMock(side_effect=send_first),
            recv=first_upstream.get,
            close=AsyncMock(),
            state=State.OPEN,
            response=SimpleNamespace(headers=Headers()),
        )
        second_socket = SimpleNamespace(
            send=AsyncMock(side_effect=send_second),
            recv=second_upstream.get,
            close=AsyncMock(),
            state=State.OPEN,
            response=SimpleNamespace(headers=Headers()),
        )

        @asynccontextmanager
        async def track_request(*args):
            yield {"status_code": None, "error": None}

        async def run(function, *args, **kwargs):
            return function(*args, **kwargs)

        state = {"token": "token", "machine": "local", "thread": "thread"}
        context = SimpleNamespace(
            database=SimpleNamespace(run=run),
            proxy_route=AsyncMock(
                return_value=(state, {}, "responses", "https://example/responses")
            ),
            request_state=Mock(return_value=(state, "turn")),
            serving_locks=defaultdict(asyncio.Lock),
            prepare_input=lambda state, payload, turn: payload,
            observe_event=AsyncMock(),
            upstream_changed=AsyncMock(),
            track_request=track_request,
            service=SimpleNamespace(
                context_records=SimpleNamespace(record_items=Mock()),
                sessions=SimpleNamespace(remember_model=AsyncMock()),
            ),
        )
        websocket = WebSocket(
            {"type": "websocket", "path": "/responses", "headers": [], "query_string": b""},
            receive=incoming.get,
            send=outgoing.put,
        )

        async def receive_event():
            message = await asyncio.wait_for(outgoing.get(), 1)
            self.assertEqual(message["type"], "websocket.send")
            return json.loads(message["text"])

        with (
            patch("nexus.responses_socket.MAX_CONNECTION_AGE", 60),
            patch("nexus.responses_socket.monotonic", side_effect=lambda: now),
            patch(
                "nexus.responses_socket.connect",
                AsyncMock(side_effect=[first_socket, second_socket]),
            ) as connect,
        ):
            task = asyncio.create_task(proxy_websocket(context, websocket, "token", "responses"))
            await incoming.put({"type": "websocket.connect"})
            try:
                self.assertEqual(
                    (await asyncio.wait_for(outgoing.get(), 1))["type"], "websocket.accept"
                )
                first_turn = [{"role": "user", "content": "turn-1"}]
                await incoming.put(
                    {
                        "type": "websocket.receive",
                        "text": json.dumps(
                            {"type": "response.create", "model": "test", "input": first_turn}
                        ),
                    }
                )
                self.assertEqual((await receive_event())["type"], "response.created")
                self.assertEqual((await receive_event())["type"], "response.completed")

                # Advance past MAX_CONNECTION_AGE before the next incremental turn.
                now = 161.0
                second_delta = [{"role": "user", "content": "turn-2"}]
                await incoming.put(
                    {
                        "type": "websocket.receive",
                        "text": json.dumps(
                            {
                                "type": "response.create",
                                "model": "test",
                                "previous_response_id": "resp-1",
                                "input": second_delta,
                            }
                        ),
                    }
                )
                self.assertEqual((await receive_event())["type"], "response.created")
                self.assertEqual((await receive_event())["type"], "response.completed")

                third_delta = [{"role": "user", "content": "turn-3"}]
                await incoming.put(
                    {
                        "type": "websocket.receive",
                        "text": json.dumps(
                            {
                                "type": "response.create",
                                "model": "test",
                                "previous_response_id": "resp-2",
                                "input": third_delta,
                            }
                        ),
                    }
                )
                self.assertEqual((await receive_event())["type"], "response.created")
                self.assertEqual((await receive_event())["type"], "response.completed")
            finally:
                await incoming.put({"type": "websocket.disconnect", "code": 1000})
                await asyncio.wait_for(task, 1)

        self.assertEqual(connect.await_count, 2)
        first_socket.close.assert_awaited_once()
        second_socket.close.assert_awaited_once()
        self.assertEqual(len(first_requests), 1)
        self.assertEqual(len(second_requests), 2)
        self.assertNotIn("previous_response_id", second_requests[0])
        self.assertEqual(
            second_requests[0]["input"],
            first_turn + [{"role": "assistant", "content": "ok-1"}] + second_delta,
        )
        self.assertEqual(second_requests[1]["previous_response_id"], "resp-2")
        self.assertEqual(second_requests[1]["input"], third_delta)

    async def test_retries_websocket_connection_limit_reached_on_fresh_upstream(self):
        incoming, outgoing = asyncio.Queue(), asyncio.Queue()
        first_upstream, second_upstream = asyncio.Queue(), asyncio.Queue()
        first_requests, second_requests = [], []

        async def send_first(body):
            payload = json.loads(body)
            first_requests.append(payload)
            if len(first_requests) == 1:
                await first_upstream.put(
                    json.dumps({"type": "response.created", "response": {"id": "resp-1"}})
                )
                await first_upstream.put(
                    json.dumps(
                        {
                            "type": "response.completed",
                            "response": {"id": "resp-1", "output": []},
                        }
                    )
                )
            else:
                await first_upstream.put(
                    json.dumps(
                        {
                            "type": "error",
                            "status": 400,
                            "error": {
                                "code": "websocket_connection_limit_reached",
                                "type": "invalid_request_error",
                                "message": "Responses websocket connection limit reached (60 minutes).",
                            },
                        }
                    )
                )

        async def send_second(body):
            payload = json.loads(body)
            second_requests.append(payload)
            response_id = f"resp-{len(second_requests) + 1}"
            await second_upstream.put(
                json.dumps({"type": "response.created", "response": {"id": response_id}})
            )
            await second_upstream.put(
                json.dumps(
                    {
                        "type": "response.completed",
                        "response": {"id": response_id, "output": []},
                    }
                )
            )

        first_socket = SimpleNamespace(
            send=AsyncMock(side_effect=send_first),
            recv=first_upstream.get,
            close=AsyncMock(),
            state=State.OPEN,
            response=SimpleNamespace(headers=Headers()),
        )
        second_socket = SimpleNamespace(
            send=AsyncMock(side_effect=send_second),
            recv=second_upstream.get,
            close=AsyncMock(),
            state=State.OPEN,
            response=SimpleNamespace(headers=Headers()),
        )

        records = []

        @asynccontextmanager
        async def track_request(*args):
            record = {"status_code": None, "error": None}
            records.append(record)
            yield record

        async def run(function, *args, **kwargs):
            return function(*args, **kwargs)

        state = {"token": "token", "machine": "local", "thread": "thread"}
        context = SimpleNamespace(
            database=SimpleNamespace(run=run),
            proxy_route=AsyncMock(
                return_value=(state, {}, "responses", "https://example/responses")
            ),
            request_state=Mock(return_value=(state, "turn")),
            serving_locks=defaultdict(asyncio.Lock),
            prepare_input=lambda state, payload, turn: payload,
            observe_event=AsyncMock(),
            upstream_changed=AsyncMock(),
            track_request=track_request,
            service=SimpleNamespace(
                context_records=SimpleNamespace(record_items=Mock()),
                sessions=SimpleNamespace(remember_model=AsyncMock()),
            ),
        )
        websocket = WebSocket(
            {"type": "websocket", "path": "/responses", "headers": [], "query_string": b""},
            receive=incoming.get,
            send=outgoing.put,
        )

        async def receive_event():
            message = await asyncio.wait_for(outgoing.get(), 1)
            self.assertEqual(message["type"], "websocket.send")
            return json.loads(message["text"])

        with patch(
            "nexus.responses_socket.connect",
            AsyncMock(side_effect=[first_socket, second_socket]),
        ) as connect:
            task = asyncio.create_task(proxy_websocket(context, websocket, "token", "responses"))
            await incoming.put({"type": "websocket.connect"})
            try:
                self.assertEqual(
                    (await asyncio.wait_for(outgoing.get(), 1))["type"], "websocket.accept"
                )
                first_turn = [{"role": "user", "content": "one"}]
                await incoming.put(
                    {
                        "type": "websocket.receive",
                        "text": json.dumps(
                            {"type": "response.create", "model": "test", "input": first_turn}
                        ),
                    }
                )
                self.assertEqual((await receive_event())["type"], "response.created")
                self.assertEqual((await receive_event())["type"], "response.completed")

                second_delta = [{"role": "user", "content": "two"}]
                await incoming.put(
                    {
                        "type": "websocket.receive",
                        "text": json.dumps(
                            {
                                "type": "response.create",
                                "model": "test",
                                "previous_response_id": "resp-1",
                                "input": second_delta,
                            }
                        ),
                    }
                )
                self.assertEqual((await receive_event())["type"], "response.created")
                self.assertEqual((await receive_event())["type"], "response.completed")

                third_delta = [{"role": "user", "content": "three"}]
                await incoming.put(
                    {
                        "type": "websocket.receive",
                        "text": json.dumps(
                            {
                                "type": "response.create",
                                "model": "test",
                                "previous_response_id": "resp-2",
                                "input": third_delta,
                            }
                        ),
                    }
                )
                self.assertEqual((await receive_event())["type"], "response.created")
                self.assertEqual((await receive_event())["type"], "response.completed")
            finally:
                await incoming.put({"type": "websocket.disconnect", "code": 1000})
                await asyncio.wait_for(task, 1)

        self.assertEqual(connect.await_count, 2)
        first_socket.close.assert_awaited_once()
        second_socket.close.assert_awaited_once()
        self.assertEqual(first_requests[1]["previous_response_id"], "resp-1")
        self.assertNotIn("previous_response_id", second_requests[0])
        self.assertEqual(second_requests[0]["input"], first_turn + second_delta)
        self.assertEqual(second_requests[1]["previous_response_id"], "resp-2")
        self.assertEqual(second_requests[1]["input"], third_delta)
        observed_types = [call.args[1]["type"] for call in context.observe_event.await_args_list]
        self.assertNotIn("error", observed_types)
        self.assertEqual(
            [(r["status_code"], r["error"]) for r in records],
            [
                (200, None),
                (400, "websocket_connection_limit_reached"),
                (200, None),
                (200, None),
            ],
        )

    async def test_retries_websocket_connection_limit_reached_without_previous_response_id(self):
        incoming, outgoing = asyncio.Queue(), asyncio.Queue()
        first_upstream, second_upstream = asyncio.Queue(), asyncio.Queue()
        second_requests = []

        async def send_first(body):
            await first_upstream.put(
                json.dumps(
                    {
                        "type": "error",
                        "status": 400,
                        "error": {
                            "code": "websocket_connection_limit_reached",
                            "type": "invalid_request_error",
                            "message": "Responses websocket connection limit reached (60 minutes).",
                        },
                    }
                )
            )

        async def send_second(body):
            second_requests.append(json.loads(body))
            await second_upstream.put(
                json.dumps({"type": "response.created", "response": {"id": "resp-1"}})
            )
            await second_upstream.put(
                json.dumps(
                    {"type": "response.completed", "response": {"id": "resp-1", "output": []}}
                )
            )

        first_socket = SimpleNamespace(
            send=AsyncMock(side_effect=send_first),
            recv=first_upstream.get,
            close=AsyncMock(),
            state=State.OPEN,
            response=SimpleNamespace(headers=Headers()),
        )
        second_socket = SimpleNamespace(
            send=AsyncMock(side_effect=send_second),
            recv=second_upstream.get,
            close=AsyncMock(),
            state=State.OPEN,
            response=SimpleNamespace(headers=Headers()),
        )

        @asynccontextmanager
        async def track_request(*args):
            yield {"status_code": None, "error": None}

        async def run(function, *args, **kwargs):
            return function(*args, **kwargs)

        state = {"token": "token", "machine": "local", "thread": "thread"}
        context = SimpleNamespace(
            database=SimpleNamespace(run=run),
            proxy_route=AsyncMock(
                return_value=(state, {}, "responses", "https://example/responses")
            ),
            request_state=Mock(return_value=(state, "turn")),
            serving_locks=defaultdict(asyncio.Lock),
            prepare_input=lambda state, payload, turn: payload,
            observe_event=AsyncMock(),
            upstream_changed=AsyncMock(),
            track_request=track_request,
            service=SimpleNamespace(
                context_records=SimpleNamespace(record_items=Mock()),
                sessions=SimpleNamespace(remember_model=AsyncMock()),
            ),
        )
        websocket = WebSocket(
            {"type": "websocket", "path": "/responses", "headers": [], "query_string": b""},
            receive=incoming.get,
            send=outgoing.put,
        )

        async def receive_event():
            message = await asyncio.wait_for(outgoing.get(), 1)
            self.assertEqual(message["type"], "websocket.send")
            return json.loads(message["text"])

        with patch(
            "nexus.responses_socket.connect",
            AsyncMock(side_effect=[first_socket, second_socket]),
        ) as connect:
            task = asyncio.create_task(proxy_websocket(context, websocket, "token", "responses"))
            await incoming.put({"type": "websocket.connect"})
            try:
                self.assertEqual(
                    (await asyncio.wait_for(outgoing.get(), 1))["type"], "websocket.accept"
                )
                first_turn = [{"role": "user", "content": "hello"}]
                await incoming.put(
                    {
                        "type": "websocket.receive",
                        "text": json.dumps(
                            {"type": "response.create", "model": "test", "input": first_turn}
                        ),
                    }
                )
                self.assertEqual((await receive_event())["type"], "response.created")
                self.assertEqual((await receive_event())["type"], "response.completed")
            finally:
                await incoming.put({"type": "websocket.disconnect", "code": 1000})
                await asyncio.wait_for(task, 1)

        self.assertEqual(connect.await_count, 2)
        first_socket.close.assert_awaited_once()
        second_socket.close.assert_awaited_once()
        self.assertEqual(len(second_requests), 1)
        self.assertEqual(second_requests[0]["input"], first_turn)
        observed_types = [call.args[1]["type"] for call in context.observe_event.await_args_list]
        self.assertNotIn("error", observed_types)

    async def test_passthrough_websocket_spools_large_history_and_rotates_cleanly(self):
        import tempfile
        from pathlib import Path

        incoming, outgoing = asyncio.Queue(), asyncio.Queue()
        first_upstream, second_upstream = asyncio.Queue(), asyncio.Queue()
        first_requests, second_requests = [], []
        now = 100.0

        async def send_first(body):
            payload = json.loads(body)
            first_requests.append(payload)
            rid = f"resp-{len(first_requests)}"
            await first_upstream.put(
                json.dumps({"type": "response.created", "response": {"id": rid}})
            )
            await first_upstream.put(
                json.dumps(
                    {
                        "type": "response.completed",
                        "response": {
                            "id": rid,
                            "output": [
                                {"role": "assistant", "content": f"out-{len(first_requests)}"}
                            ],
                        },
                    }
                )
            )

        async def send_second(body):
            payload = json.loads(body)
            second_requests.append(payload)
            rid = f"rot-{len(second_requests)}"
            await second_upstream.put(
                json.dumps({"type": "response.created", "response": {"id": rid}})
            )
            await second_upstream.put(
                json.dumps({"type": "response.completed", "response": {"id": rid, "output": []}})
            )

        first_socket = SimpleNamespace(
            send=AsyncMock(side_effect=send_first),
            recv=first_upstream.get,
            close=AsyncMock(),
            state=State.OPEN,
            response=SimpleNamespace(headers=Headers()),
        )
        second_socket = SimpleNamespace(
            send=AsyncMock(side_effect=send_second),
            recv=second_upstream.get,
            close=AsyncMock(),
            state=State.OPEN,
            response=SimpleNamespace(headers=Headers()),
        )

        @asynccontextmanager
        async def track_request(*args):
            yield {"status_code": None, "error": None}

        async def run(function, *args, **kwargs):
            return function(*args, **kwargs)

        with tempfile.TemporaryDirectory() as tmpdir:
            state = {
                "token": "token",
                "machine": "local",
                "thread": "thread",
                "meta": json.dumps({"mode": "passthrough"}),
            }
            prepare_inputs = []

            def prepare_input(s, payload, turn):
                prepare_inputs.append(payload["input"])
                return payload

            context = SimpleNamespace(
                database=SimpleNamespace(run=run, path=Path(tmpdir) / "search.sqlite"),
                proxy_route=AsyncMock(
                    return_value=(
                        state,
                        {"mode": "passthrough"},
                        "responses",
                        "https://example/responses",
                    )
                ),
                request_state=Mock(return_value=(state, "turn")),
                serving_locks=defaultdict(asyncio.Lock),
                prepare_input=prepare_input,
                observe_event=AsyncMock(),
                upstream_changed=AsyncMock(),
                track_request=track_request,
                service=SimpleNamespace(
                    context_records=SimpleNamespace(record_items=Mock()),
                    sessions=SimpleNamespace(remember_model=AsyncMock()),
                ),
            )
            websocket = WebSocket(
                {"type": "websocket", "path": "/responses", "headers": [], "query_string": b""},
                receive=incoming.get,
                send=outgoing.put,
            )

            async def receive_event():
                message = await asyncio.wait_for(outgoing.get(), 1)
                self.assertEqual(message["type"], "websocket.send")
                return json.loads(message["text"])

            with (
                patch("nexus.responses_socket.REPLAY_SPOOL_BYTES", 128),
                patch("nexus.responses_socket.MAX_CONNECTION_AGE", 60),
                patch("nexus.responses_socket.monotonic", side_effect=lambda: now),
                patch(
                    "nexus.responses_socket.connect",
                    AsyncMock(side_effect=[first_socket, second_socket]),
                ),
            ):
                task = asyncio.create_task(
                    proxy_websocket(context, websocket, "token", "responses")
                )
                await incoming.put({"type": "websocket.connect"})
                try:
                    self.assertEqual(
                        (await asyncio.wait_for(outgoing.get(), 1))["type"], "websocket.accept"
                    )
                    turn1 = [{"role": "user", "content": "X" * 512}]
                    await incoming.put(
                        {
                            "type": "websocket.receive",
                            "text": json.dumps(
                                {"type": "response.create", "model": "test", "input": turn1}
                            ),
                        }
                    )
                    self.assertEqual((await receive_event())["type"], "response.created")
                    self.assertEqual((await receive_event())["type"], "response.completed")

                    # Turn 2: passthrough delta path passes only the delta, not the full history.
                    turn2 = [{"role": "user", "content": "delta-2"}]
                    await incoming.put(
                        {
                            "type": "websocket.receive",
                            "text": json.dumps(
                                {
                                    "type": "response.create",
                                    "model": "test",
                                    "previous_response_id": "resp-1",
                                    "input": turn2,
                                }
                            ),
                        }
                    )
                    self.assertEqual((await receive_event())["type"], "response.created")
                    self.assertEqual((await receive_event())["type"], "response.completed")

                    # Turn 3: trigger rotation; full spooled history must be reloaded and replayed.
                    now = 161.0
                    turn3 = [{"role": "user", "content": "delta-3"}]
                    await incoming.put(
                        {
                            "type": "websocket.receive",
                            "text": json.dumps(
                                {
                                    "type": "response.create",
                                    "model": "test",
                                    "previous_response_id": "resp-2",
                                    "input": turn3,
                                }
                            ),
                        }
                    )
                    self.assertEqual((await receive_event())["type"], "response.created")
                    self.assertEqual((await receive_event())["type"], "response.completed")
                finally:
                    await incoming.put({"type": "websocket.disconnect", "code": 1000})
                    await asyncio.wait_for(task, 1)

            self.assertEqual(prepare_inputs, [turn1, turn2, turn3])
            self.assertEqual(first_requests[1]["previous_response_id"], "resp-1")
            self.assertEqual(first_requests[1]["input"], turn2)
            self.assertNotIn("previous_response_id", second_requests[0])
            self.assertEqual(
                second_requests[0]["input"],
                turn1
                + [{"role": "assistant", "content": "out-1"}]
                + turn2
                + [{"role": "assistant", "content": "out-2"}]
                + turn3,
            )
