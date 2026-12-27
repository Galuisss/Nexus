import io
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import zstandard

from nexus.errors import NexusError
from nexus.message_history import MessageHistory, rollout_records
from nexus.shared_context import _rfind_in_file, frozen_context, frozen_usage


def jsonl(*records):
    return b"".join(json.dumps(record).encode() + b"\n" for record in records)


class SharedContextTests(unittest.IsolatedAsyncioTestCase):
    def test_rollout_keeps_records_after_a_failed_write(self):
        before = {"type": "session_meta", "payload": {"id": "parent"}}
        after = {"type": "turn_context", "payload": {"model": "model"}}
        data = jsonl(before) + b'{"type":"reasoning","encrypted_content":"partial\n'
        data += jsonl(after) + b'{"type":"message","text":"\xe4\xb8'
        with self.assertLogs("nexus.message_history", level="WARNING") as logs:
            self.assertEqual(rollout_records(data), [before, after])
        self.assertEqual(len(logs.output), 2)

    async def test_shared_context_keeps_the_fork_boundary_across_a_damaged_record(self):
        prefix = jsonl(
            {"type": "session_meta", "payload": {"id": "parent"}},
            {"type": "event_msg", "payload": {"type": "task_started", "turn_id": "turn"}},
        )
        prefix += b'{"type":"response_item","payload":{"type":"reasoning","text":"partial\n'
        prefix += jsonl(
            {
                "type": "event_msg",
                "payload": {
                    "type": "item_completed",
                    "turn_id": "turn",
                    "item": {
                        "id": "command",
                        "aggregated_output": "saved output",
                        "exit_code": 0,
                        "status": "completed",
                    },
                },
            },
            {
                "type": "response_item",
                "payload": {
                    "type": "function_call",
                    "call_id": "pending",
                    "name": "tool",
                    "arguments": "{}",
                },
            },
        )
        parent = prefix + jsonl(
            {
                "type": "response_item",
                "payload": {"type": "function_call_output", "call_id": "pending"},
            },
            {"type": "event_msg", "payload": {"type": "task_started", "turn_id": "later"}},
        )
        side = jsonl(
            {
                "type": "session_meta",
                "payload": {
                    "id": "side",
                    "history_base": {"thread_id": "parent", "end_byte_offset": len(prefix)},
                },
            }
        )
        history = SimpleNamespace(
            read=AsyncMock(side_effect=[("side.jsonl", side), ("parent.jsonl", parent)]),
            ancestor_path=AsyncMock(return_value="parent.jsonl"),
        )
        service = SimpleNamespace(
            message_history=history,
            rpc=AsyncMock(
                return_value={
                    "data": [
                        {
                            "id": "turn",
                            "items": [
                                {
                                    "id": "command",
                                    "type": "commandExecution",
                                    "aggregatedOutput": "later output",
                                    "exitCode": 1,
                                    "status": "failed",
                                }
                            ],
                        }
                    ]
                }
            ),
        )
        with self.assertLogs("nexus.message_history", level="WARNING"):
            context = await frozen_context(
                service, "local", {"id": "side", "path": "side.jsonl"}, []
            )
        self.assertEqual(
            context,
            [
                {
                    "id": "turn",
                    "items": [
                        {
                            "id": "command",
                            "type": "commandExecution",
                            "aggregatedOutput": "saved output",
                            "exitCode": 0,
                            "status": "completed",
                        },
                        {
                            "id": "pending",
                            "type": "functionCall",
                            "name": "tool",
                            "arguments": "{}",
                            "status": "inProgress",
                        },
                    ],
                }
            ],
        )
        self.assertEqual(service.rpc.await_args.args[2]["threadId"], "parent")

    async def test_usage_survives_a_damaged_tail(self):
        usage = {
            "total_tokens": 15,
            "input_tokens": 10,
            "cached_input_tokens": 2,
            "output_tokens": 5,
            "reasoning_output_tokens": 1,
        }
        data = (
            jsonl(
                {"type": "session_meta", "payload": {"id": "parent"}},
                {
                    "type": "event_msg",
                    "payload": {
                        "type": "token_count",
                        "info": {
                            "total_token_usage": usage,
                            "last_token_usage": usage,
                            "model_context_window": 1000,
                        },
                    },
                },
            )
            + b'{"type":"response_item","payload":{"type":"reasoning"'
        )
        service = SimpleNamespace(
            message_history=SimpleNamespace(read=AsyncMock(return_value=("parent.jsonl", data)))
        )
        with self.assertLogs("nexus.message_history", level="WARNING"):
            result = await frozen_usage(service, "local", {"path": "parent.jsonl"})
        self.assertEqual(result["total"]["totalTokens"], 15)
        self.assertEqual(result["modelContextWindow"], 1000)

    async def test_frozen_context_uses_paginated_items_for_huge_turn(self):
        records = [
            {"type": "session_meta", "payload": {"id": "parent"}},
            {"type": "event_msg", "payload": {"type": "task_started", "turn_id": "huge-turn"}},
        ]
        for idx in range(250):
            records.append(
                {
                    "type": "event_msg",
                    "payload": {
                        "type": "item_completed",
                        "turn_id": "huge-turn",
                        "item": {"id": f"item-{idx}", "status": "completed"},
                    },
                }
            )
        parent = jsonl(*records)
        side = jsonl(
            {
                "type": "session_meta",
                "payload": {
                    "id": "side",
                    "history_base": {"thread_id": "parent", "end_byte_offset": len(parent)},
                },
            }
        )
        history = SimpleNamespace(
            read=AsyncMock(side_effect=[("side.jsonl", side), ("parent.jsonl", parent)]),
            ancestor_path=AsyncMock(return_value="parent.jsonl"),
        )
        rpc_calls = []

        async def rpc(machine_id, method, params):
            rpc_calls.append((method, params))
            return {
                "data": [
                    {"id": f"item-{idx}", "type": "agentMessage", "text": f"m{idx}"}
                    for idx in reversed(range(50, 250))
                ]
            }

        service = SimpleNamespace(message_history=history, rpc=rpc)
        context = await frozen_context(service, "local", {"id": "side", "path": "side.jsonl"}, [])
        self.assertEqual(rpc_calls[0][0], "thread/items/list")
        self.assertEqual(rpc_calls[0][1]["limit"], 200)
        self.assertEqual(len(context[0]["items"]), 200)
        self.assertEqual(context[0]["items"][0]["id"], "item-50")
        self.assertEqual(context[0]["items"][-1]["id"], "item-249")

    async def test_local_message_history_read_bypasses_rpc_and_supports_zst_and_end(self):
        with tempfile.TemporaryDirectory() as directory:
            raw_path = Path(directory) / "rollout.jsonl"
            content = b'{"type":"session_meta","payload":{"id":"t1"}}\n{"type":"event_msg"}\n'
            raw_path.write_bytes(content)

            service = SimpleNamespace(
                machine=lambda mid: {"id": mid, "transport": "local"},
                rpc=AsyncMock(side_effect=AssertionError("fs/readFile must not be called")),
            )
            history = MessageHistory(service)

            actual, data = await history.read("local", str(raw_path))
            self.assertEqual(actual, str(raw_path))
            self.assertEqual(data, content)

            actual, prefix = await history.read("local", str(raw_path), 20)
            self.assertEqual(actual, str(raw_path))
            self.assertEqual(prefix, content[:20])

            raw_path.unlink()
            zst_path = Path(f"{raw_path}.zst")
            zst_path.write_bytes(zstandard.ZstdCompressor().compress(content))

            actual, data = await history.read("local", str(raw_path))
            self.assertEqual(actual, str(zst_path))
            self.assertEqual(data, content)

            actual, prefix = await history.read("local", str(raw_path), 20)
            self.assertEqual(actual, str(zst_path))
            self.assertEqual(prefix, content[:20])

            with self.assertRaises(NexusError) as ctx:
                await history.read("local", str(Path(directory) / "missing.jsonl"))
            self.assertEqual(ctx.exception.status_code, 404)

    async def test_ssh_message_history_read_bypasses_rpc_and_supports_zst_and_end(self):
        content = b'{"type":"session_meta","payload":{"id":"ssh-1"}}\n{"type":"event_msg"}\n'
        compressed = zstandard.ZstdCompressor().compress(content)
        service = SimpleNamespace(
            machine=lambda mid: {
                "id": mid,
                "transport": "ssh",
                "host": "example.internal",
                "user": "alice",
                "port": 2222,
            },
            rpc=AsyncMock(side_effect=AssertionError("fs/readFile must not be called")),
        )
        history = MessageHistory(service)

        def fake_proc(stdout: bytes, stderr: bytes = b"", returncode: int = 0):
            proc = SimpleNamespace(
                returncode=returncode,
                communicate=AsyncMock(return_value=(stdout, stderr)),
                kill=lambda: None,
                wait=AsyncMock(return_value=returncode),
            )
            return proc

        with patch(
            "nexus.message_history.asyncio.create_subprocess_exec",
            AsyncMock(return_value=fake_proc(b"/remote/r.jsonl\0" + content[:25])),
        ) as spawn:
            actual, data = await history.read("ssh-1", "/remote/r.jsonl", 25)
            self.assertEqual(actual, "/remote/r.jsonl")
            self.assertEqual(data, content[:25])
            argv = spawn.await_args.args
            self.assertEqual(argv[0], "ssh")
            self.assertIn("alice@example.internal", argv)
            self.assertIn("25", argv[-1])

        with patch(
            "nexus.message_history.asyncio.create_subprocess_exec",
            AsyncMock(return_value=fake_proc(b"/remote/r.jsonl.zst\0" + compressed)),
        ):
            actual, data = await history.read("ssh-1", "/remote/r.jsonl", 20)
            self.assertEqual(actual, "/remote/r.jsonl.zst")
            self.assertEqual(data, content[:20])

        with patch(
            "nexus.message_history.asyncio.create_subprocess_exec",
            AsyncMock(return_value=fake_proc(b"", b"No such file (os error 2)", 2)),
        ):
            with self.assertRaises(NexusError) as ctx:
                await history.read("ssh-1", "/remote/missing.jsonl")
            self.assertEqual(ctx.exception.status_code, 404)

    def test_rfind_in_file_finds_marker_across_chunk_boundary(self):
        needle = b'"task_started"'
        # Place needle across the 64-byte chunk boundary (offset 60..74)
        buf = b"x" * 60 + needle + b"y" * 50
        stream = io.BytesIO(buf)
        self.assertEqual(_rfind_in_file(stream, needle, len(buf), chunk_size=64), 60)
        # Respect search_end strictly
        self.assertEqual(_rfind_in_file(stream, needle, 70, chunk_size=64), -1)

    async def test_local_frozen_context_scans_large_rollout_tail_without_rpc(self):
        with tempfile.TemporaryDirectory() as directory:
            sessions = Path(directory) / "sessions"
            sessions.mkdir()
            parent_path = sessions / "rollout-parent.jsonl"
            side_path = sessions / "rollout-side.jsonl"

            filler = jsonl(
                {"type": "response_item", "payload": {"type": "message", "text": "A" * 65536}}
            )
            prefix = (
                jsonl(
                    {"type": "session_meta", "payload": {"id": "parent"}},
                    {"type": "event_msg", "payload": {"type": "task_started", "turn_id": "old"}},
                    {
                        "type": "event_msg",
                        "payload": {
                            "type": "item_completed",
                            "turn_id": "old",
                            "item": {"id": "old-item", "status": "completed"},
                        },
                    },
                )
                + filler * 40  # > 2 MiB to trigger tail scan
                + jsonl(
                    {"type": "event_msg", "payload": {"type": "task_started", "turn_id": "target"}},
                    {
                        "type": "event_msg",
                        "payload": {
                            "type": "item_completed",
                            "turn_id": "target",
                            "item": {
                                "id": "cmd-1",
                                "aggregated_output": "frozen output",
                                "exit_code": 0,
                                "status": "completed",
                            },
                        },
                    },
                    {
                        "type": "response_item",
                        "payload": {
                            "type": "function_call",
                            "call_id": "call-pending",
                            "name": "lookup",
                            "arguments": '{"q":"x"}',
                        },
                    },
                    # Trailing empty turn must be skipped in favor of "target"
                    {"type": "event_msg", "payload": {"type": "task_started", "turn_id": "empty"}},
                )
            )
            after_boundary = jsonl(
                {
                    "type": "response_item",
                    "payload": {"type": "function_call_output", "call_id": "call-pending"},
                },
                {"type": "event_msg", "payload": {"type": "task_started", "turn_id": "after"}},
                {
                    "type": "event_msg",
                    "payload": {
                        "type": "item_completed",
                        "turn_id": "after",
                        "item": {"id": "after-item", "status": "completed"},
                    },
                },
            )
            parent_path.write_bytes(prefix + after_boundary)
            side_path.write_bytes(
                jsonl(
                    {
                        "type": "session_meta",
                        "payload": {
                            "id": "side",
                            "history_base": {"thread_id": "parent", "end_byte_offset": len(prefix)},
                        },
                    }
                )
            )

            async def rpc(machine_id, method, params):
                self.assertNotEqual(method, "fs/readFile")
                self.assertEqual(method, "thread/turns/list")
                self.assertEqual(params["threadId"], "parent")
                return {
                    "data": [
                        {
                            "id": "target",
                            "items": [
                                {
                                    "id": "cmd-1",
                                    "type": "commandExecution",
                                    "aggregatedOutput": "mutated",
                                    "exitCode": 1,
                                    "status": "failed",
                                }
                            ],
                        }
                    ]
                }

            service = SimpleNamespace(
                machine=lambda mid: {"id": mid, "transport": "local"},
                rpc=rpc,
            )
            history = MessageHistory(service)
            history.ancestor_path = AsyncMock(return_value=str(parent_path))
            service.message_history = history

            context = await frozen_context(
                service, "local", {"id": "side", "path": str(side_path)}, []
            )
            self.assertEqual(
                context,
                [
                    {
                        "id": "target",
                        "items": [
                            {
                                "id": "cmd-1",
                                "type": "commandExecution",
                                "aggregatedOutput": "frozen output",
                                "exitCode": 0,
                                "status": "completed",
                            },
                            {
                                "id": "call-pending",
                                "type": "functionCall",
                                "name": "lookup",
                                "arguments": '{"q":"x"}',
                                "status": "inProgress",
                            },
                        ],
                    }
                ],
            )

    async def test_local_frozen_context_handles_zst_ancestor_and_non_attached_side(self):
        with tempfile.TemporaryDirectory() as directory:
            parent_raw = jsonl(
                {"type": "session_meta", "payload": {"id": "parent"}},
                {"type": "event_msg", "payload": {"type": "task_started", "turn_id": "t1"}},
                {
                    "type": "event_msg",
                    "payload": {
                        "type": "item_completed",
                        "turn_id": "t1",
                        "item": {"id": "m1", "status": "completed"},
                    },
                },
            )
            parent_base = Path(directory) / "parent.jsonl"
            Path(f"{parent_base}.zst").write_bytes(zstandard.ZstdCompressor().compress(parent_raw))
            side_path = Path(directory) / "side.jsonl"
            side_path.write_bytes(
                jsonl(
                    {
                        "type": "session_meta",
                        "payload": {
                            "id": "side",
                            "history_base": {
                                "thread_id": "parent",
                                "end_byte_offset": len(parent_raw),
                            },
                        },
                    }
                )
            )
            service = SimpleNamespace(
                machine=lambda mid: {"id": mid, "transport": "local"},
                rpc=AsyncMock(
                    return_value={
                        "data": [
                            {
                                "id": "t1",
                                "items": [{"id": "m1", "type": "agentMessage", "text": "hello"}],
                            }
                        ]
                    }
                ),
            )
            history = MessageHistory(service)
            history.ancestor_path = AsyncMock(return_value=str(parent_base))
            service.message_history = history

            context = await frozen_context(
                service, "local", {"id": "side", "path": str(side_path)}, []
            )
            self.assertEqual(context[0]["id"], "t1")
            self.assertEqual(context[0]["items"][0]["id"], "m1")

            # Non-attached side stops at <side_conversation> boundary
            standalone = Path(directory) / "standalone.jsonl"
            standalone.write_bytes(
                jsonl(
                    {"type": "session_meta", "payload": {"id": "standalone"}},
                    {"type": "event_msg", "payload": {"type": "task_started", "turn_id": "t1"}},
                    {
                        "type": "event_msg",
                        "payload": {
                            "type": "item_completed",
                            "turn_id": "t1",
                            "item": {"id": "m1", "status": "completed"},
                        },
                    },
                    {
                        "type": "response_item",
                        "payload": {
                            "type": "message",
                            "role": "developer",
                            "content": [{"type": "input_text", "text": "<side_conversation>"}],
                        },
                    },
                    {"type": "event_msg", "payload": {"type": "task_started", "turn_id": "t2"}},
                    {
                        "type": "event_msg",
                        "payload": {
                            "type": "item_completed",
                            "turn_id": "t2",
                            "item": {"id": "m2", "status": "completed"},
                        },
                    },
                )
            )
            context = await frozen_context(
                service, "local", {"id": "standalone", "path": str(standalone)}, []
            )
            self.assertEqual(context[0]["id"], "t1")
            self.assertEqual(context[0]["items"][0]["id"], "m1")

    async def test_local_frozen_usage_scans_large_rollout_tail_and_follows_history_base(self):
        with tempfile.TemporaryDirectory() as directory:
            parent_path = Path(directory) / "parent.jsonl"
            side_path = Path(directory) / "side.jsonl"
            usage_before = {
                "total_tokens": 120,
                "input_tokens": 100,
                "cached_input_tokens": 10,
                "output_tokens": 20,
                "reasoning_output_tokens": 5,
            }
            usage_after = {
                "total_tokens": 999,
                "input_tokens": 900,
                "cached_input_tokens": 0,
                "output_tokens": 99,
                "reasoning_output_tokens": 0,
            }
            filler = jsonl(
                {"type": "response_item", "payload": {"type": "message", "text": "B" * 65536}}
            )
            prefix = (
                jsonl({"type": "session_meta", "payload": {"id": "parent"}})
                + filler * 40
                + jsonl(
                    {
                        "type": "event_msg",
                        "payload": {
                            "type": "token_count",
                            "info": {
                                "total_token_usage": usage_before,
                                "last_token_usage": usage_before,
                                "model_context_window": 200000,
                            },
                        },
                    },
                    {"type": "event_msg", "payload": {"type": "token_count", "info": None}},
                )
            )
            after = jsonl(
                {
                    "type": "event_msg",
                    "payload": {
                        "type": "token_count",
                        "info": {
                            "total_token_usage": usage_after,
                            "last_token_usage": usage_after,
                            "model_context_window": 200000,
                        },
                    },
                }
            )
            parent_path.write_bytes(prefix + after)
            side_path.write_bytes(
                jsonl(
                    {
                        "type": "session_meta",
                        "payload": {
                            "id": "side",
                            "history_base": {"thread_id": "parent", "end_byte_offset": len(prefix)},
                        },
                    }
                )
            )

            service = SimpleNamespace(
                machine=lambda mid: {"id": mid, "transport": "local"},
                rpc=AsyncMock(side_effect=AssertionError("fs/readFile must not be called")),
            )
            history = MessageHistory(service)
            history.ancestor_path = AsyncMock(return_value=str(parent_path))
            service.message_history = history

            result = await frozen_usage(service, "local", {"path": str(side_path)})
            self.assertEqual(result["total"]["totalTokens"], 120)
            self.assertEqual(result["modelContextWindow"], 200000)
