"""Slow request logging and event-loop stalls with the blocked Python stack."""

import logging
import sys
import threading
import time
import traceback
from typing import Literal
from uuid import uuid4

from pydantic import BaseModel, Field

logger = logging.getLogger(__name__)


class ClientConnectionEvent(BaseModel):
    reason: Literal["probe-failed", "stream-error", "disconnected", "recovered"]
    failures: int = Field(default=0, ge=0)
    silent_ms: float = Field(default=0, ge=0)
    elapsed_ms: float = Field(default=0, ge=0)


class LoopMonitor:
    def start(self, loop):
        self.loop = loop
        self.thread_id = threading.get_ident()
        self.last_tick = time.monotonic()
        self.stopped = threading.Event()
        self._tick()
        self.thread = threading.Thread(target=self._watch, name="nexus-watchdog", daemon=True)
        self.thread.start()

    def _tick(self):
        self.last_tick = time.monotonic()
        self.timer = self.loop.call_later(0.1, self._tick)

    def _watch(self):
        reported = 0
        while not self.stopped.wait(0.5):
            now = time.monotonic()
            lag = now - self.last_tick
            if lag >= 1 and now - reported >= 5:
                frame = sys._current_frames().get(self.thread_id)
                stack = "".join(traceback.format_stack(frame)) if frame else ""
                logger.warning("Event loop stalled %.3fs\n%s", lag, stack)
                reported = now

    def close(self):
        self.timer.cancel()
        self.stopped.set()


class RequestDiagnostics:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        started = time.monotonic()
        request_id = uuid4().hex[:12]
        scope["nexus_request_id"] = request_id
        status, first_byte, streaming, disconnected = 0, None, False, False

        async def receive_message():
            nonlocal disconnected
            message = await receive()
            if message["type"] == "http.disconnect":
                disconnected = True
            return message

        async def send_message(message):
            nonlocal status, first_byte, streaming
            if message["type"] == "http.response.start":
                status = message["status"]
                first_byte = time.monotonic() - started
                headers = message.get("headers", [])
                streaming = any(
                    key == b"content-type" and b"text/event-stream" in value
                    for key, value in headers
                )
                message = {
                    **message,
                    "headers": [*headers, (b"x-nexus-request-id", request_id.encode())],
                }
            await send(message)

        try:
            await self.app(scope, receive_message, send_message)
        finally:
            elapsed = time.monotonic() - started
            duration = first_byte if streaming and first_byte is not None else elapsed
            if duration >= 1 or status >= 500:
                route = scope.get("route")
                logger.warning(
                    "HTTP slow id=%s method=%s route=%s status=%s headers=%.3fs total=%.3fs disconnected=%s",
                    request_id,
                    scope["method"],
                    route.path if route else scope["path"],
                    status,
                    first_byte if first_byte is not None else elapsed,
                    elapsed,
                    disconnected,
                )
