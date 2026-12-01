import json
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock

from nexus.message_history import rollout_records
from nexus.shared_context import frozen_context, frozen_usage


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
