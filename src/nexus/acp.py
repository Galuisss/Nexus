"""Official Antigravity CLI commands and multiplexed Agent Client Protocol transport."""

import asyncio
import json
import logging
import os
import re
from contextlib import suppress
from datetime import datetime

from .errors import NexusError
from .runtime import machine_command

logger = logging.getLogger(__name__)


def is_agy(identifier):
    return isinstance(identifier, str) and identifier.startswith("agy:")


async def launch(machine, *args, **options):
    try:
        return await asyncio.create_subprocess_exec(
            *machine_command(machine, ["agy", *args]),
            env={**os.environ, **machine.get("env", {})},
            stdout=asyncio.subprocess.PIPE,
            **options,
        )
    except OSError as exc:
        raise NexusError(str(exc), status_code=503) from exc


async def cli(machine, *args):
    process = await launch(
        machine, *args, stdin=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE
    )
    try:
        output, error = await asyncio.wait_for(process.communicate(), 18)
    except TimeoutError as exc:
        raise NexusError("Antigravity CLI 超时", status_code=504) from exc
    finally:
        if process.returncode is None:
            with suppress(ProcessLookupError):
                process.kill()
            await process.wait()
    if process.returncode:
        raise NexusError(
            (error or output).decode(errors="replace").strip()[-500:] or "Antigravity CLI 未登录",
            status_code=502,
        )
    return output.decode().strip()


def model_parts(identifier):
    match = re.fullmatch(r"(.+)-(none|low|medium|high|xhigh|max)", identifier)
    return match.groups() if match else (identifier, None)


def catalog(output):
    models = {}
    for line in output.splitlines():
        identifier, sep, label = line.partition("\t")
        if not sep:
            continue
        key, effort = model_parts(identifier)
        model = f"agy:{key}"
        if effort:
            label = re.sub(r" \([^()]+\)$", "", label)
        preset = models.setdefault(
            model,
            {
                "id": model,
                "model": model,
                "backend": "agy",
                "displayName": label,
                "description": "Antigravity",
                "isDefault": False,
                "defaultReasoningEffort": effort,
                "supportedReasoningEfforts": [],
                "inputModalities": ["text", "image"],
                "serviceTiers": [],
                "additionalSpeedTiers": [],
            },
        )
        if effort:
            preset["supportedReasoningEfforts"].append(
                {"reasoningEffort": effort, "description": ""}
            )
    levels = ("none", "low", "medium", "high", "xhigh", "max")
    for preset in models.values():
        preset["supportedReasoningEfforts"].sort(
            key=lambda item: levels.index(item["reasoningEffort"])
        )
    return list(models.values())


def quota(output):
    try:
        groups = json.loads(output)["command"]["data"]["groups"]
        limits = {}
        for group in groups:
            limit = {"limitName": group["name"], "primary": None, "secondary": None}
            for bucket in group["buckets"]:
                window = bucket["window"]
                if window not in {"5h", "weekly"}:
                    continue
                reset = bucket.get("reset_time")
                limit["primary" if window == "5h" else "secondary"] = {
                    "usedPercent": round(100 * (1 - bucket["remaining_fraction"]), 2),
                    "windowDurationMins": 300 if window == "5h" else 10080,
                    "resetsAt": int(datetime.fromisoformat(reset).timestamp()) if reset else None,
                }
            limits[group["name"]] = limit
        return {"rateLimitsByLimitId": limits}
    except (KeyError, TypeError, ValueError) as exc:
        raise NexusError("无法读取 Google 额度", status_code=502) from exc


class ACP:
    def __init__(self, process, on_message):
        self.process = process
        self.on_message = on_message
        self.sequence = 0
        self.pending = {}
        self.reader = asyncio.create_task(self._read(), name="agy-acp")

    @classmethod
    async def connect(cls, machine, on_message):
        process = await launch(
            machine,
            "acp",
            stdin=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            limit=64 * 1024 * 1024,
        )
        client = cls(process, on_message)
        try:
            await client.request(
                "initialize",
                protocolVersion=1,
                clientCapabilities={},
                clientInfo={"name": "nexus", "version": "0.1.0"},
            )
        except BaseException:
            await client.close()
            raise
        return client

    async def _read(self):
        error = "Antigravity ACP 连接已断开"
        try:
            async for line in self.process.stdout:
                message = json.loads(line)
                if "method" in message:
                    await self.on_message(self, message)
                elif (future := self.pending.get(message["id"])) and not future.done():
                    if "error" in message:
                        problem = message["error"]
                        future.set_exception(
                            NexusError(
                                problem["message"], code=problem.get("code"), status_code=502
                            )
                        )
                    else:
                        future.set_result(message.get("result") or {})
        except Exception as exc:
            logger.exception("Antigravity ACP reader failed")
            error = str(exc)
        finally:
            for future in list(self.pending.values()):
                if not future.done():
                    future.set_exception(NexusError(error, status_code=502))
            self.process.stdin.close()

    async def write(self, **message):
        try:
            self.process.stdin.write(
                json.dumps({"jsonrpc": "2.0", **message}, ensure_ascii=False).encode() + b"\n"
            )
            await self.process.stdin.drain()
        except (OSError, RuntimeError) as exc:
            raise NexusError("Antigravity ACP 连接已断开", status_code=502) from exc

    async def request(self, method, **params):
        self.sequence += 1
        key = self.sequence
        future = self.pending[key] = asyncio.get_running_loop().create_future()
        try:
            async with asyncio.timeout(None if method == "session/prompt" else 60):
                await self.write(id=key, method=method, params=params)
                return await future
        except TimeoutError as exc:
            raise NexusError("Antigravity ACP 超时", status_code=504) from exc
        finally:
            self.pending.pop(key, None)

    async def close(self):
        self.process.stdin.close()
        try:
            await asyncio.wait_for(self.process.wait(), 3)
        except TimeoutError:
            with suppress(ProcessLookupError):
                self.process.kill()
            await self.process.wait()
        await self.reader
