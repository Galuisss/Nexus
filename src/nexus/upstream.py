"""Shared upstream connections with recovery after proxy tunnel failures."""

import asyncio
import logging
from collections import defaultdict
from contextlib import asynccontextmanager

import anyio
import httpx

logger = logging.getLogger(__name__)
CONNECT_FAILURES = (httpx.ConnectError, httpx.ConnectTimeout, httpx.ProxyError, httpx.PoolTimeout)


class UpstreamHTTPClient:
    def __init__(self):
        self._client = self._new_client()
        self._users = defaultdict(int)

    @staticmethod
    def _new_client():
        return httpx.AsyncClient(timeout=httpx.Timeout(600, connect=30, write=30, pool=5))

    @asynccontextmanager
    async def stream(self, method, url, **kwargs):
        for attempt in range(2):
            client = self._client
            self._users[client] += 1
            response = None
            try:
                try:
                    response = await client.send(
                        client.build_request(method, url, **kwargs), stream=True
                    )
                except CONNECT_FAILURES as error:
                    # Failed CONNECT/TLS handshakes can occupy httpcore pool slots.
                    # Retire that pool while its other responses finish normally.
                    if self._client is client:
                        self._client = self._new_client()
                        logger.warning(
                            "Replaced upstream connection pool after %s", type(error).__name__
                        )
                    if attempt == 0:
                        continue
                    raise
                yield response
                return
            finally:
                with anyio.CancelScope(shield=True):
                    try:
                        if response is not None:
                            await response.aclose()
                    finally:
                        self._users[client] -= 1
                        if not self._users[client]:
                            del self._users[client]
                            if client is not self._client:
                                await client.aclose()

    async def aclose(self):
        await asyncio.gather(*(client.aclose() for client in {self._client, *self._users}))
