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
            prepare_input=lambda state, payload, turn: (payload, []),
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
