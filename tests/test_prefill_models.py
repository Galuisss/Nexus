import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from nexus.core import SessionService
from nexus.database import Database
from nexus.prefill_models import read_context, saved_prefill_model
from nexus.session_state import SessionState


def record(kind, payload):
    return json.dumps({"type": kind, "payload": payload}).encode() + b"\n"


class PrefillStateTests(unittest.TestCase):
    def test_selection_does_not_replace_persisted_prefill(self):
        with tempfile.TemporaryDirectory() as directory:
            database = Database(Path(directory))
            state = SessionState(database)
            key = ("local", "thread")
            state.remember_prefill_model(key, "cached-model")
            state.apply(
                "local",
                "thread/settings/updated",
                {"threadId": "thread", "threadSettings": {"model": "selected-model"}},
            )
            state.apply_result(
                "local",
                "thread/resume",
                {"threadId": "thread"},
                {"model": "selected-model", "thread": {"id": "thread"}},
            )
            state.apply_result(
                "local",
                "turn/start",
                {"threadId": "thread", "model": "selected-model"},
                {"turn": {"id": "turn"}},
            )
            self.assertEqual(state.last_models[key], "cached-model")
            state.apply("local", "thread/closed", {"threadId": "thread"})
            state.clear_machine("local")
            database.close()

            database = Database(Path(directory))
            state = SessionState(database)
            self.assertEqual(state.last_models[key], "cached-model")
            state.remember_prefill_model(key, "next-prefill-model")
            self.assertEqual(SessionState(database).last_models[key], "next-prefill-model")
            state.apply("local", "thread/deleted", {"threadId": "thread"})
            self.assertEqual(SessionState(database).last_models, {})
            database.close()

    def test_reader_handles_large_tail_and_inherited_byte_boundary(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "rollout.jsonl"
            prefix = record("session_meta", {"id": "parent"})
            prefix += record("turn_context", {"model": "earlier-model"})
            path.write_bytes(
                prefix
                + record("turn_context", {"model": "latest-model"})
                + record("response_item", {"output": "工具输出" * 70000})
            )
            self.assertEqual(read_context(path)["model"], "latest-model")
            self.assertEqual(read_context(path, len(prefix))["model"], "earlier-model")


class PrefillDefaultsTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.service = SessionService(Path(self.directory.name))
        self.path = Path(self.directory.name) / "rollout.jsonl"
        self.path.write_bytes(
            record("session_meta", {"id": "thread"})
            + record("turn_context", {"model": "prefilled-model"})
        )
        self.thread = {
            "id": "thread",
            "path": str(self.path),
            "cwd": self.directory.name,
            "model": "selected-model",
        }
        self.service.sessions.remember_thread("local", self.thread)
        self.service.sessions.remember_settings(("local", "thread"), {"model": "selected-model"})

    async def asyncTearDown(self):
        await self.service.close()
        self.directory.cleanup()

    async def test_resume_and_side_fork_use_prefill_while_explicit_model_is_retained(self):
        for method in ("thread/resume", "thread/fork"):
            with self.subTest(method=method):
                params = {"threadId": "thread"}
                with patch.object(
                    self.service, "rpc", AsyncMock(return_value={"thread": self.thread})
                ):
                    actual = await self.service._session_model_params("local", method, params)
                self.assertEqual(actual["model"], "prefilled-model")
                self.assertEqual(params, {"threadId": "thread"})
                for explicit in (
                    {"model": "explicit-model"},
                    {"config": {"model": "explicit-model"}},
                ):
                    params = {"threadId": "thread", **explicit}
                    actual = await self.service._session_model_params("local", method, params)
                    self.assertEqual(actual, params)

    async def test_native_prefill_updates_from_saved_context(self):
        await self.service._notification(
            "local",
            "thread/settings/updated",
            {"threadId": "thread", "threadSettings": {"model": "selected-model"}},
        )
        self.assertEqual(self.service.sessions.last_models, {})
        await self.service._notification(
            "local",
            "thread/tokenUsage/updated",
            {"threadId": "thread", "turnId": "turn", "tokenUsage": {}},
        )
        await asyncio.gather(*self.service.observer_tasks)
        self.assertEqual(self.service.sessions.last_models[("local", "thread")], "prefilled-model")
        with self.path.open("ab") as file:
            file.write(record("turn_context", {"model": "next-prefill-model"}))
        await self.service._remember_prefill_model("local", "thread")
        self.assertEqual(
            self.service.sessions.last_models[("local", "thread")], "next-prefill-model"
        )

    async def test_inherited_history_uses_its_saved_byte_boundary(self):
        end = self.path.stat().st_size
        with self.path.open("ab") as file:
            file.write(record("turn_context", {"model": "later-parent-model"}))
        side = self.path.parent / "side.jsonl"
        side.write_bytes(
            record(
                "session_meta", {"history_base": {"thread_id": "thread", "end_byte_offset": end}}
            )
        )

        async def ancestor(*args):
            return str(self.path)

        self.service.message_history.ancestor_path = ancestor
        model = await saved_prefill_model(self.service, "local", {**self.thread, "path": str(side)})
        self.assertEqual(model, "prefilled-model")
