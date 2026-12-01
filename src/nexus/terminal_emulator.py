"""One Node worker maintains xterm state for the service's PTYs."""

from __future__ import annotations

import asyncio
import json
import shutil
import struct
from pathlib import Path

from .errors import NexusError


class TerminalEmulator:
    def __init__(self):
        self.process = None
        self.reader = None
        self.pending = {}
        self.sequence = 0
        self.lock = asyncio.Lock()

    async def start(self):
        async with self.lock:
            if self.process is not None:
                return
            node = shutil.which("node")
            if not node:
                raise NexusError("交互终端需要 Node.js，请安装 Node.js 22 或更新版本")
            self.process = await asyncio.create_subprocess_exec(
                node,
                str(Path(__file__).with_name("terminal_emulator.cjs")),
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
            )
            self.reader = asyncio.create_task(self._read())
            await self.request("ping")

    def send(self, method: str, **params):
        self.process.stdin.write((json.dumps({"method": method, **params}) + "\n").encode())

    def enqueue(self, method: str, **params):
        self.sequence += 1
        request_id = self.sequence
        future = asyncio.get_running_loop().create_future()
        self.pending[request_id] = future
        future.add_done_callback(lambda _: self.pending.pop(request_id, None))
        self.send(method, requestId=request_id, **params)
        return future

    async def request(self, method: str, **params):
        future = self.enqueue(method, **params)
        await self.process.stdin.drain()
        return await future

    async def _read(self):
        try:
            while True:
                length = struct.unpack("!I", await self.process.stdout.readexactly(4))[0]
                result = json.loads(await self.process.stdout.readexactly(length))
                future = self.pending.get(result["requestId"])
                if future is not None and not future.done():
                    if "error" in result:
                        future.set_exception(NexusError(result["error"]))
                    else:
                        future.set_result(result.get("result"))
        except (asyncio.IncompleteReadError, OSError) as exc:
            for future in self.pending.values():
                if not future.done():
                    future.set_exception(NexusError("终端状态进程已退出：{0}", values=(str(exc),)))

    async def close(self):
        if self.process is None:
            return
        self.process.stdin.close()
        await self.process.wait()
        await self.reader
