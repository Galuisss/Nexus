import unittest
from unittest.mock import patch

import httpcore
import httpx
from httpcore._backends.mock import AsyncMockStream

from nexus.upstream import UpstreamHTTPClient


class UpstreamHTTPTests(unittest.IsolatedAsyncioTestCase):
    async def test_tls_failures_release_pool_slots_and_recover(self):
        offline = True
        clients = []

        class Stream(AsyncMockStream):
            async def start_tls(self, *args, **kwargs):
                if offline:
                    raise httpcore.ConnectError("VPN tunnel closed during TLS")
                return self

        class Backend(httpcore.AsyncNetworkBackend):
            async def connect_tcp(self, *args, **kwargs):
                return Stream(
                    [
                        b"HTTP/1.1 200 Connection established\r\n\r\n",
                        b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\n{}",
                    ]
                )

        def new_client():
            transport = httpx.AsyncHTTPTransport()
            transport._pool = httpcore.AsyncHTTPProxy(
                "http://proxy.example:8080", max_connections=2, network_backend=Backend()
            )
            client = httpx.AsyncClient(transport=transport, timeout=0.05)
            clients.append(client)
            return client

        with patch.object(UpstreamHTTPClient, "_new_client", side_effect=new_client):
            upstream = UpstreamHTTPClient()
            try:
                for _ in range(3):
                    with self.assertRaises(httpx.ConnectError):
                        async with upstream.stream("GET", "https://upstream.example/models"):
                            self.fail("TLS handshake should fail")
                self.assertTrue(all(client.is_closed for client in clients[:-1]))
                offline = False
                async with upstream.stream("GET", "https://upstream.example/models") as response:
                    self.assertEqual(await response.aread(), b"{}")
            finally:
                await upstream.aclose()
        self.assertTrue(all(client.is_closed for client in clients))

    async def test_pool_replacement_preserves_another_stream(self):
        clients = []

        class Stream(httpx.AsyncByteStream):
            async def __aiter__(self):
                yield b"still running"

        def respond(request):
            if request.url.path == "/failed":
                raise httpx.ConnectError("VPN reset", request=request)
            return httpx.Response(200, stream=Stream())

        def new_client():
            handler = respond if not clients else lambda request: httpx.Response(200, json={})
            client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
            clients.append(client)
            return client

        with patch.object(UpstreamHTTPClient, "_new_client", side_effect=new_client):
            upstream = UpstreamHTTPClient()
            try:
                async with upstream.stream("GET", "https://upstream.example/active") as active:
                    async with upstream.stream("GET", "https://upstream.example/failed") as retried:
                        self.assertEqual(retried.status_code, 200)
                    self.assertFalse(clients[0].is_closed)
                    self.assertEqual(await active.aread(), b"still running")
                self.assertTrue(clients[0].is_closed)
            finally:
                await upstream.aclose()

    async def test_pool_timeout_retries_once_with_a_fresh_client(self):
        clients = []

        def exhausted(request):
            raise httpx.PoolTimeout("stale pool", request=request)

        def new_client():
            handler = exhausted if not clients else lambda request: httpx.Response(200, json={})
            client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
            clients.append(client)
            return client

        with patch.object(UpstreamHTTPClient, "_new_client", side_effect=new_client):
            upstream = UpstreamHTTPClient()
            try:
                async with upstream.stream(
                    "POST", "https://upstream.example/responses"
                ) as response:
                    self.assertEqual(response.status_code, 200)
                self.assertEqual(len(clients), 2)
                self.assertTrue(clients[0].is_closed)
            finally:
                await upstream.aclose()
