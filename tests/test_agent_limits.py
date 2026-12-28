import asyncio
import tempfile
import unittest
from collections import defaultdict
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, call, patch

from nexus.agent_limits import (
    EXPOSE_SERVICE_TIER_KEY,
    LIMIT_KEY,
    NATIVE_LIMIT_CEILING,
    UNLOAD_GRACE_SECONDS,
    V2_LIMIT_KEY,
    AgentLimits,
)
from nexus.database import Database
from nexus.errors import NexusError
from nexus.events import EventBroker


class AgentLimitTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.database = Database(Path(self.directory.name))
        self.service = SimpleNamespace(
            database=self.database,
            demo=True,
            closing=False,
            observer_tasks=set(),
            turn_locks=defaultdict(asyncio.Lock),
            sessions=SimpleNamespace(
                thread_settings={},
                fresh_threads={},
                thread_details={},
                active_turns={},
                remember_thread=lambda machine_id, thread: None,
            ),
            events=EventBroker(),
            rpc=AsyncMock(return_value={}),
            active_turn_id=AsyncMock(side_effect=lambda machine, thread: "turn-" + thread),
            read_goal=AsyncMock(return_value={"goal": None}),
            send_message=AsyncMock(return_value={"turnId": "next"}),
        )
        self.control = AgentLimits(self.service)
        self.key = ("local", "root")
        self.state = self.control._initial(3, 3, {LIMIT_KEY: 3})
        self.state.update(target=1, targetOverride=1, phase="draining", members=["child"])
        self.control._save(self.key, self.state)
        self.control.parents[("local", "child")] = "root"

    async def asyncTearDown(self):
        self.service.closing = True
        await self.control.close()
        await asyncio.gather(*self.service.observer_tasks, return_exceptions=True)
        await self.service.events.close()
        self.database.close()
        self.directory.cleanup()

    async def test_pause_preserves_handoff_and_resume_starts_only_root(self):
        self.control.loaded_tree = AsyncMock(
            side_effect=[
                {name: {"status": {"type": "active"}} for name in ("root", "child")},
                {name: {"status": {"type": "idle"}} for name in ("root", "child")},
            ]
        )
        await self.control.pause(*self.key)
        self.assertEqual(self.state["execution"], "paused")
        self.assertEqual(self.state["phase"], "draining")
        self.assertEqual((self.state["current"], self.state["target"]), (3, 1))
        stopped = [call.args[2]["threadId"] for call in self.service.rpc.call_args_list]
        self.assertEqual(stopped, ["root", "child"])
        self.assertTrue(
            await self.control.gate_message(*self.key, {"actor": "agent", "text": "result"})
        )
        self.assertFalse(await self.control.gate_message(*self.key, {"text": "resume"}))
        self.assertEqual(self.state["execution"], "enabled")
        self.service.send_message.assert_not_called()
        with self.database.lock:
            count = self.database.connection.execute(
                "SELECT count(*) FROM agent_tree_mail"
            ).fetchone()[0]
        self.assertEqual(count, 1)

    async def test_handoff_keeps_old_capacity_and_blocks_new_agents(self):
        denied = await self.control.hook(*self.key, "PreToolUse", "collaborationspawn_agent")
        self.assertEqual(denied["hookSpecificOutput"]["permissionDecision"], "deny")
        for tool in ("mcp__nexus__create_thread", "mcp__nexus__fork_thread"):
            denied = await self.control.hook(*self.key, "PreToolUse", tool)
            self.assertEqual(denied["hookSpecificOutput"]["permissionDecision"], "deny")
        permitted = await self.control.hook(*self.key, "PreToolUse", "collaborationfollowup_task")
        self.assertNotIn("permissionDecision", permitted["hookSpecificOutput"])
        self.assertEqual(self.state["current"], 3)
        with self.assertRaisesRegex(NexusError, "主代理"):
            await self.control.complete("local", "child")

    async def test_handoff_confirmation_waits_for_running_child(self):
        tree = {"root": {"status": {"type": "idle"}}, "child": {"status": {"type": "active"}}}
        self.control.loaded_tree = AsyncMock(side_effect=lambda key: tree)
        self.control._switch = AsyncMock()
        await self.control.complete(*self.key)
        await asyncio.sleep(0.01)
        self.control._switch.assert_not_called()
        tree["child"]["status"]["type"] = "idle"
        await asyncio.wait_for(self.control.tasks[self.key], 2)
        self.control._switch.assert_awaited_once()

    async def test_switch_and_restart_retain_pause_and_agent_identity(self):
        self.state.update(phase="switching", execution="paused", handoffComplete=True)
        self.control._save(self.key, self.state)
        restored = AgentLimits(self.service)
        self.assertEqual(restored.trees[self.key]["phase"], "switching")
        self.assertEqual(restored.key("local", "child"), self.key)
        await restored._switch(self.key, {})
        state = restored.trees[self.key]
        self.assertEqual(
            (state["current"], state["phase"], state["execution"]), (1, "normal", "paused")
        )
        self.assertEqual(state["members"], ["child"])
        request = self.service.rpc.call_args_list[0].args
        self.assertEqual(request[1], "thread/resume")
        self.assertEqual(request[2]["config"][LIMIT_KEY], NATIVE_LIMIT_CEILING)
        self.assertEqual(request[2]["config"][V2_LIMIT_KEY], NATIVE_LIMIT_CEILING + 1)
        self.assertEqual(state["nativeLimit"], NATIVE_LIMIT_CEILING)
        self.service.send_message.assert_not_called()
        await restored.close()

    async def test_cancel_lowering_restores_normal_scheduling(self):
        self.control.loaded_tree = AsyncMock(return_value={})
        await self.control.set_limit(*self.key, 3)
        self.assertEqual(
            (self.state["phase"], self.state["current"], self.state["target"]), ("normal", 3, 3)
        )
        self.assertFalse(self.control.settings(*self.key)["agentLimitPending"])

    async def test_switching_buffers_human_input_and_records_resume_intent(self):
        self.state.update(phase="switching", execution="paused")
        self.assertTrue(
            await self.control.gate_message(*self.key, {"text": "continue after switching"})
        )
        self.assertEqual(self.state["execution"], "enabled")
        with self.assertRaisesRegex(NexusError, "切换"):
            await self.control.set_limit(*self.key, 2)

    async def test_retained_child_is_released_and_restored(self):
        idle = {"status": {"type": "idle"}}
        self.control.loaded_tree = AsyncMock(return_value={"child": idle})
        self.control._loaded_ids = AsyncMock(side_effect=[["child"], []])
        self.service.rpc.side_effect = [{"thread": idle}, {}, {"thread": {"archived": True}}, {}]
        with patch("nexus.agent_limits.UNLOAD_GRACE_SECONDS", 0):
            await self.control._wait_unloaded(self.key, {"child"})
        self.assertEqual(
            self.service.rpc.await_args_list,
            [
                call("local", method, {"threadId": "child"})
                for method in ("thread/read", "thread/archive", "thread/read", "thread/unarchive")
            ],
        )
        self.assertNotIn("restoreChild", self.state)

    async def test_retained_root_reopens_input_and_delivers_queued_message(self):
        self.state.update(phase="switching", target=5, targetOverride=5)
        body = {"text": "continue", "clientUserMessageId": "latest"}
        await self.control.gate_message(*self.key, body)
        self.service.demo = False
        self.service.runtime = SimpleNamespace(status={"local": {"status": "connected"}})
        self.control.loaded_tree = AsyncMock(return_value={"root": {"status": {"type": "idle"}}})
        self.control._loaded_ids = AsyncMock(return_value=["root"])
        with (
            patch("nexus.agent_limits.UNLOAD_GRACE_SECONDS", 0),
            self.assertLogs("nexus.agent_limits"),
        ):
            await self.control._run(self.key)
        await asyncio.gather(*self.service.observer_tasks)
        self.service.send_message.assert_awaited_once_with(*self.key, body)
        self.assertFalse(self.control.suppressed(*self.key))
        self.assertEqual((self.state["current"], self.state["target"]), (3, 3))
        self.assertTrue(self.state["error"])
        self.service.rpc.assert_awaited_once_with(
            "local", "thread/unsubscribe", {"threadId": "root"}
        )

    async def test_validation(self):
        for invalid in (0, -1, True, 1.5, "3"):
            with self.subTest(value=invalid), self.assertRaises(NexusError):
                self.control.validate(invalid)

    async def test_empty_session_survives_runtime_replacement(self):
        self.service.sessions.thread_details = {self.key: {"id": "root", "cwd": "/project"}}
        self.service.sessions.fresh_threads[self.key] = {"id": "root", "turns": []}
        await self.control._switch(self.key, {})
        fresh = self.service.sessions.fresh_threads[self.key]
        self.assertEqual(fresh["turns"], [])
        self.assertEqual(fresh["id"], "root")

    async def test_pause_during_switch_only_records_pause_intent(self):
        self.state["phase"] = "switching"
        await self.control.pause(*self.key)
        self.assertEqual(self.state["execution"], "paused")
        self.assertEqual(self.state["phase"], "switching")
        self.service.rpc.assert_not_called()

    async def test_goal_continuation_stays_paused_after_switch_interruption(self):
        self.state.update(phase="switching", execution="paused", switchGoal=True)
        await self.control._switch(self.key, {})
        self.assertTrue(self.state["resumeGoal"])
        self.assertNotIn("switchGoal", self.state)
        calls = [call.args for call in self.service.rpc.call_args_list]
        self.assertFalse(any(method == "thread/goal/set" for _, method, _ in calls))

    async def test_explicit_goal_change_clears_automatic_resume_intent(self):
        self.state.update(switchGoal=True, resumeGoal=True)
        await self.control.goal_changed(*self.key)
        self.assertNotIn("switchGoal", self.state)
        self.assertNotIn("resumeGoal", self.state)

    async def test_resume_keeps_provider_without_replaying_initial_model_settings(self):
        config = {
            LIMIT_KEY: 3,
            "model": "initial-model",
            "model_reasoning_effort": "high",
            "model_provider": "custom",
            "model_providers.custom.base_url": "https://provider.example",
        }
        self.control.remember_result(
            "local", "thread/start", {"config": config}, {"thread": {"id": "new"}}
        )
        params = await self.control.prepare("local", "thread/resume", {"threadId": "new"})
        self.assertNotIn("model", params["config"])
        self.assertNotIn("model_reasoning_effort", params["config"])
        self.assertEqual(params["config"]["model_provider"], "custom")
        self.assertTrue(params["config"]["features.defer_mailbox_preemption"])
        self.assertEqual(
            params["config"]["model_providers.custom.base_url"], "https://provider.example"
        )
        child = await self.control.prepare("local", "thread/resume", {"threadId": "child"})
        self.assertTrue(child["config"]["features.defer_mailbox_preemption"])

    async def test_reduction_without_children_holds_goal_until_switch(self):
        self.service.demo = False
        self.state.update(members=[], phase="normal", target=3, targetOverride=3)
        self.service.read_goal.return_value = {"goal": {"status": "active"}}
        self.control.loaded_tree = AsyncMock(return_value={"root": {"status": {"type": "active"}}})
        self.control.schedule = Mock()
        await self.control.set_limit(*self.key, 1)
        self.assertTrue(self.state["handoffComplete"])
        self.assertTrue(self.state["switchGoal"])
        self.assertIn(
            (
                "local",
                "thread/goal/set",
                {"threadId": "root", "status": "paused", "origin": "automatic"},
            ),
            [call.args for call in self.service.rpc.call_args_list],
        )

    async def test_cached_hook_approvals_skip_switch_on_new_threads_and_restart(self):
        self.service.demo = False
        self.service.nexus_url = "http://127.0.0.1:8765"
        self.service.machine = Mock(return_value={"transport": "local"})
        hook_key = "/<session-flags>/config.toml:pre_tool_use:0:0"

        def hooks_response(trusted: bool, digest: str):
            return {
                "data": [
                    {
                        "hooks": [
                            {
                                "source": "sessionFlags",
                                "server": "nexus",
                                "tool": "agent_control_hook",
                                "key": hook_key,
                                "currentHash": digest,
                                "trustStatus": "trusted" if trusted else "untrusted",
                                "enabled": trusted,
                            }
                        ]
                    }
                ]
            }

        self.service.rpc = AsyncMock(
            side_effect=[
                {"config": {}},
                hooks_response(False, "sha256:v1"),
                {"config": {}},
                hooks_response(True, "sha256:v1"),
                {"config": {}},
                hooks_response(True, "sha256:v1"),
                {"config": {}},
                hooks_response(False, "sha256:v2"),
            ]
        )
        self.control.loaded_tree = AsyncMock(return_value={})
        self.control._switch = AsyncMock()

        first = await self.control.prepare("local", "thread/start", {"cwd": "/work"})
        self.assertNotIn("hooks.state", first["config"])
        self.control.remember_result("local", "thread/start", first, {"thread": {"id": "t1"}})
        await self.control.activate_hooks("local", "t1")
        self.control._switch.assert_awaited_once()

        second = await self.control.prepare("local", "thread/start", {"cwd": "/work"})
        self.assertEqual(
            second["config"]["hooks.state"],
            {hook_key: {"enabled": True, "trusted_hash": "sha256:v1"}},
        )
        self.control.remember_result("local", "thread/start", second, {"thread": {"id": "t2"}})
        await self.control.activate_hooks("local", "t2")
        self.control._switch.assert_awaited_once()

        restarted = AgentLimits(self.service)
        restarted.loaded_tree = AsyncMock(return_value={})
        restarted._switch = AsyncMock()
        third = await restarted.prepare("local", "thread/start", {"cwd": "/work"})
        self.assertEqual(
            third["config"]["hooks.state"],
            {hook_key: {"enabled": True, "trusted_hash": "sha256:v1"}},
        )
        restarted.remember_result("local", "thread/start", third, {"thread": {"id": "t3"}})
        await restarted.activate_hooks("local", "t3")
        restarted._switch.assert_not_awaited()

        fourth = await restarted.prepare("local", "thread/start", {"cwd": "/work"})
        restarted.remember_result("local", "thread/start", fourth, {"thread": {"id": "t4"}})
        await restarted.activate_hooks("local", "t4")
        restarted._switch.assert_awaited_once()
        self.assertEqual(
            restarted.trees[("local", "t4")]["config"]["hooks.state"][hook_key]["trusted_hash"],
            "sha256:v2",
        )
        await restarted.close()

    async def test_wait_unloaded_tolerates_shutdown_beyond_two_seconds(self):
        self.assertGreater(UNLOAD_GRACE_SECONDS, 2)
        times = iter([100.0, 102.01, 102.11])
        fake_loop = SimpleNamespace(time=lambda: next(times))
        self.control._loaded_ids = AsyncMock(side_effect=[["root"], ["root"], []])
        with (
            patch("nexus.agent_limits.asyncio.get_running_loop", return_value=fake_loop),
            patch("nexus.agent_limits.asyncio.sleep", new=AsyncMock()),
        ):
            await self.control._wait_unloaded(self.key, {"root"})
        self.assertEqual(self.control._loaded_ids.await_count, 3)

    async def test_list_agents_resolves_tree_from_root_or_subagent_and_sorts_running_first(self):
        self.service.demo = False
        remembered = {}

        def remember(machine_id, thread):
            remembered[(machine_id, thread["id"])] = thread

        self.service.sessions.thread_details = remembered
        self.service.sessions.remember_thread = remember

        threads = {
            "root": {
                "id": "root",
                "name": "Main task",
                "status": {"type": "idle"},
                "createdAt": 100,
                "updatedAt": 500,
                "recencyAt": 500,
            },
            "child": {
                "id": "child",
                "parentThreadId": "root",
                "source": {
                    "subAgent": {
                        "thread_spawn": {
                            "parent_thread_id": "root",
                            "depth": 1,
                            "agent_path": "/root/alpha",
                            "agent_nickname": "Alpha",
                        }
                    }
                },
                "agentNickname": "Alpha",
                "status": {"type": "notLoaded"},
                "createdAt": 110,
                "updatedAt": 200,
                "recencyAt": 200,
            },
            "running-b": {
                "id": "running-b",
                "parentThreadId": "root",
                "source": {
                    "subAgent": {
                        "thread_spawn": {
                            "parent_thread_id": "root",
                            "depth": 1,
                            "agent_path": "/root/beta",
                            "agent_nickname": "Beta",
                        }
                    }
                },
                "agentNickname": "Beta",
                "status": {"type": "active", "activeFlags": []},
                "createdAt": 120,
                "updatedAt": 600,
                "recencyAt": 600,
            },
            "grandchild": {
                "id": "grandchild",
                "parentThreadId": "running-b",
                "source": {
                    "subAgent": {
                        "thread_spawn": {
                            "parent_thread_id": "running-b",
                            "depth": 2,
                            "agent_path": "/root/beta/worker",
                            "agent_nickname": "Gamma",
                        }
                    }
                },
                "agentNickname": "Gamma",
                "status": {"type": "active", "activeFlags": []},
                "createdAt": 130,
                "updatedAt": 610,
                "recencyAt": 610,
            },
            "recent-idle": {
                "id": "recent-idle",
                "parentThreadId": "root",
                "source": {
                    "subAgent": {
                        "thread_spawn": {
                            "parent_thread_id": "root",
                            "depth": 1,
                            "agent_path": "/root/recent",
                            "agent_nickname": "Delta",
                        }
                    }
                },
                "agentNickname": "Delta",
                "status": {"type": "idle"},
                "createdAt": 140,
                "updatedAt": 550,
                "recencyAt": 550,
            },
        }
        self.state["members"] = ["child", "deleted-member"]
        self.control._save(self.key, self.state)

        async def fake_rpc(machine_id, method, params):
            if method == "thread/loaded/list":
                return {"data": ["root", "running-b", "grandchild", "recent-idle"]}
            if method == "thread/read":
                tid = params["threadId"]
                if tid not in threads:
                    raise NexusError("not found", status_code=404)
                return {"thread": dict(threads[tid])}
            return {}

        self.service.rpc = AsyncMock(side_effect=fake_rpc)

        # Querying from the depth-2 grandchild still resolves /root and the whole tree.
        result = await self.control.list_agents("local", "grandchild")
        self.assertEqual(result["rootThreadId"], "root")
        self.assertEqual(result["currentThreadId"], "grandchild")
        self.assertEqual(
            [(item["id"], item["agentPath"], item["running"]) for item in result["data"]],
            [
                ("running-b", "/root/beta", True),
                ("grandchild", "/root/beta/worker", True),
                ("root", "/root", False),
                ("recent-idle", "/root/recent", False),
                ("child", "/root/alpha", False),
            ],
        )

        # When /root is also running, /root appears at the very top of the running section.
        threads["root"]["status"] = {"type": "active", "activeFlags": []}
        self.service.tool_context = SimpleNamespace(has_proxy=lambda m, t: True)
        self.service.sessions.thread_settings = {("local", "root"): {"serviceTier": "priority"}}
        self.state["subagentSettings"] = {"grandchild": {"serviceTier": "priority"}}
        result_root_running = await self.control.list_agents("local", "root")
        self.assertEqual(
            [item["id"] for item in result_root_running["data"]],
            ["root", "running-b", "grandchild", "recent-idle", "child"],
        )
        tiers = {item["id"]: item["serviceTier"] for item in result_root_running["data"]}
        self.assertEqual(
            tiers,
            {
                "root": "priority",
                "running-b": "default",
                "grandchild": "priority",
                "recent-idle": "default",
                "child": "default",
            },
        )

    async def test_update_subagent_settings_persists_only_running_descendants(self):
        threads = {
            "root": {"id": "root", "model": "original", "status": {"type": "active"}},
        }
        for tid, parent in [
            ("child", "root"),
            ("nested", "child"),
            ("idle", "root"),
            ("other", "outside"),
        ]:
            threads[tid] = {
                "id": tid,
                "status": {"type": "idle" if tid == "idle" else "active"},
                "source": {"subAgent": {"thread_spawn": {"parent_thread_id": parent}}},
            }

        async def rpc(machine_id, method, params):
            if method == "model/list":
                return {
                    "data": [
                        {
                            "model": "new",
                            "supportedReasoningEfforts": [{"reasoningEffort": "high"}],
                            "serviceTiers": [{"id": "priority"}],
                        }
                    ]
                }
            if method == "thread/read":
                return {"thread": threads[params["threadId"]]}
            self.assertEqual(method, "thread/loaded/list")
            return {"data": list(threads)}

        self.service.rpc = rpc
        patch_settings = {"model": "new", "reasoningEffort": "high", "serviceTier": "priority"}
        result = await self.control.update_subagent_settings("local", "nested", patch_settings)
        self.assertEqual(result["updated"], 2)
        self.assertCountEqual(result["threadIds"], ["child", "nested"])
        await self.control.update_subagent_settings(*self.key, {"serviceTier": "default"})
        with self.assertRaises(NexusError):
            await self.control.update_subagent_settings(*self.key, {"reasoningEffort": "bad"})
        threads["idle"]["status"]["type"] = "active"
        restored = AgentLimits(self.service)
        tree = await restored.list_agents(*self.key)
        agents = {agent["id"]: agent for agent in tree["data"]}
        self.assertTrue(agents["idle"]["running"])
        self.assertIsNone(agents["idle"]["model"])
        self.assertNotIn("other", agents)
        self.assertEqual(agents["root"]["model"], "original")
        self.assertNotIn("serviceTier", restored.settings(*self.key))
        for tid in ["child", "nested"]:
            for field, value in {**patch_settings, "serviceTier": "default"}.items():
                self.assertEqual(agents[tid][field], value)
                self.assertEqual(restored.settings("local", tid)[field], value)
        restored.parents["local", "later"] = "root"
        self.assertNotIn("model", restored.settings("local", "later"))
        await restored.close()

    async def test_native_event_registers_spawned_subagents_immediately(self):
        await self.control.native_event(
            "local",
            "thread/started",
            {
                "thread": {
                    "id": "fresh-child",
                    "source": {
                        "subAgent": {
                            "thread_spawn": {
                                "parent_thread_id": "root",
                                "depth": 1,
                                "agent_path": "/root/fresh",
                            }
                        }
                    },
                }
            },
        )
        self.assertIn("fresh-child", self.control.trees[self.key]["members"])
        self.assertEqual(self.control.parents[("local", "fresh-child")], "root")

    async def test_loaded_tree_ignores_ephemeral_or_unloaded_threads(self):
        async def fake_rpc(machine_id, method, params):
            if method == "thread/loaded/list":
                return {"data": ["root", "ephemeral-gone", "no-rollout", "child"]}
            if method == "thread/read":
                tid = params["threadId"]
                if tid == "ephemeral-gone":
                    raise NexusError(f"thread not loaded: {tid}", code=-32600)
                if tid == "no-rollout":
                    raise NexusError(f"no rollout found for thread id {tid}", code=-32600)
                if tid == "child":
                    return {
                        "thread": {
                            "id": "child",
                            "parentThreadId": "root",
                            "source": {"subAgent": {"thread_spawn": {"parent_thread_id": "root"}}},
                            "status": {"type": "active"},
                        }
                    }
                return {"thread": {"id": tid, "status": {"type": "idle"}}}
            return {}

        self.service.rpc = AsyncMock(side_effect=fake_rpc)
        tree = await self.control.loaded_tree(self.key)
        self.assertEqual(set(tree), {"root", "child"})

        async def broken_rpc(machine_id, method, params):
            if method == "thread/loaded/list":
                return {"data": ["root"]}
            raise NexusError("机器连接已断开", status_code=503)

        self.service.rpc = AsyncMock(side_effect=broken_rpc)
        with self.assertRaises(NexusError) as ctx:
            await self.control.loaded_tree(self.key)
        self.assertEqual(ctx.exception.status_code, 503)

    async def test_pause_recovers_from_unloaded_child_stale_turn_and_unsubscribed_thread(self):
        self.service.sessions.active_turns = {
            ("local", "child-stale"): "stale-turn",
            ("local", "child-gone"): "gone-turn",
            ("local", "child-unsub"): "unsub-turn",
        }
        resumed = set()
        interrupted = []
        tree_state = {
            "root": {"status": {"type": "active"}},
            "child-gone": {"status": {"type": "active"}},
            "child-stale": {"status": {"type": "active"}},
            "child-unsub": {"status": {"type": "active"}},
        }

        async def fake_loaded_tree(key):
            return {tid: dict(val) for tid, val in tree_state.items()}

        async def fake_active_turn_id(machine_id, tid):
            if cached := self.service.sessions.active_turns.get((machine_id, tid)):
                return cached
            if tid == "child-stale":
                return "fresh-turn"
            return f"turn-{tid}"

        async def fake_rpc(machine_id, method, params):
            if method == "thread/resume":
                resumed.add(params["threadId"])
                return {}
            if method == "turn/interrupt":
                tid, turn_id = params["threadId"], params["turnId"]
                if tid == "child-gone":
                    tree_state.pop("child-gone", None)
                    raise NexusError(f"thread not found: {tid}", code=-32600)
                if tid == "child-stale" and turn_id == "stale-turn":
                    raise NexusError(
                        "expected active turn id `fresh-turn` but found `stale-turn`",
                        code=-32600,
                    )
                if tid == "child-unsub" and tid not in resumed:
                    raise NexusError(f"connection is not subscribed to thread '{tid}'", code=-32600)
                interrupted.append((tid, turn_id))
                tree_state[tid]["status"] = {"type": "idle"}
                return {}
            return {}

        self.control.loaded_tree = AsyncMock(side_effect=fake_loaded_tree)
        self.service.active_turn_id = AsyncMock(side_effect=fake_active_turn_id)
        self.service.rpc = AsyncMock(side_effect=fake_rpc)

        result = await self.control.pause(*self.key)
        self.assertEqual(result["agentControl"]["execution"], "paused")
        self.assertEqual(self.state["execution"], "paused")
        self.assertIsNone(self.state["error"])
        self.assertEqual(resumed, {"child-unsub"})
        self.assertEqual(
            interrupted,
            [
                ("root", "turn-root"),
                ("child-stale", "fresh-turn"),
                ("child-unsub", "unsub-turn"),
            ],
        )
        self.assertNotIn(("local", "child-gone"), self.service.sessions.active_turns)
        self.assertNotIn(("local", "child-stale"), self.service.sessions.active_turns)

    async def test_pause_caller_cancellation_still_completes_tree_pause(self):
        release = asyncio.Event()
        calls = 0

        async def slow_loaded_tree(key):
            nonlocal calls
            calls += 1
            if calls == 1:
                await release.wait()
                return {"root": {"status": {"type": "active"}}}
            return {"root": {"status": {"type": "idle"}}}

        self.control.loaded_tree = AsyncMock(side_effect=slow_loaded_tree)
        caller = asyncio.create_task(self.control.pause(*self.key))
        await asyncio.sleep(0.01)
        self.assertEqual(self.state["execution"], "stopping")
        caller.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await caller
        release.set()
        await asyncio.wait_for(self.control.pausing[self.key], 2)
        self.assertEqual(self.state["execution"], "paused")

    async def test_pause_unrecoverable_error_rolls_back_stopping_state(self):
        self.control.loaded_tree = AsyncMock(
            side_effect=NexusError("unexpected runtime error", status_code=500)
        )
        with self.assertLogs("nexus.agent_limits"), self.assertRaises(NexusError):
            await self.control.pause(*self.key)
        self.assertEqual(self.state["execution"], "enabled")
        self.assertEqual(self.state["error"], "unexpected runtime error")

    async def test_pause_disconnect_keeps_stopping_and_reconnect_completes_to_paused(self):
        self.service.demo = False
        self.service.runtime = SimpleNamespace(status={"local": {"status": "disconnected"}})
        self.control.loaded_tree = AsyncMock(
            side_effect=NexusError("机器连接已断开", status_code=503)
        )
        with self.assertLogs("nexus.agent_limits"), self.assertRaises(NexusError):
            await self.control.pause(*self.key)
        self.assertEqual(self.state["execution"], "stopping")

        self.service.runtime.status["local"]["status"] = "connected"
        self.control.loaded_tree = AsyncMock(return_value={"root": {"status": {"type": "idle"}}})
        self.control.connected("local")
        await asyncio.wait_for(self.control.pausing[self.key], 2)
        self.assertEqual(self.state["execution"], "paused")

    async def test_subagent_pause_ignores_already_stopped_descendants(self):
        self.control.loaded_tree = AsyncMock(
            return_value={
                "child": {
                    "id": "child",
                    "parentThreadId": "root",
                    "source": {"subAgent": {"thread_spawn": {"parent_thread_id": "root"}}},
                    "status": {"type": "active"},
                },
                "grandchild": {
                    "id": "grandchild",
                    "parentThreadId": "child",
                    "source": {"subAgent": {"thread_spawn": {"parent_thread_id": "child"}}},
                    "status": {"type": "active"},
                },
            }
        )
        stopped = []

        async def fake_rpc(machine_id, method, params):
            if method == "turn/interrupt":
                if params["threadId"] == "child":
                    raise NexusError("no active turn to interrupt", code=-32600)
                stopped.append(params["threadId"])
            return {}

        self.service.rpc = AsyncMock(side_effect=fake_rpc)
        await self.control.pause("local", "child")
        self.assertEqual(stopped, ["grandchild"])

    async def test_live_increase_applies_immediately_without_runtime_switch(self):
        self.service.demo = False
        self.service.nexus_url = "http://127.0.0.1:8765"
        self.service.machine = Mock(return_value={"transport": "local"})
        self.service.runtime = SimpleNamespace(status={"local": {"status": "connected"}})
        self.service.read_goal.return_value = {"goal": {"status": "active"}}
        hook_key = "/<session-flags>/config.toml:pre_tool_use:0:0"
        self.service.rpc = AsyncMock(
            side_effect=[
                {"config": {}},
                {
                    "data": [
                        {
                            "hooks": [
                                {
                                    "source": "sessionFlags",
                                    "server": "nexus",
                                    "tool": "agent_control_hook",
                                    "key": hook_key,
                                    "currentHash": "sha256:v1",
                                    "trustStatus": "trusted",
                                    "enabled": True,
                                }
                            ]
                        }
                    ]
                },
                {},
            ]
        )
        prepared, logical_limit = await self.control.prepare_request(
            "local", "thread/start", {"cwd": "/work", "maxSubagents": 2}
        )
        self.assertEqual(logical_limit, 2)
        self.assertEqual(prepared["config"][LIMIT_KEY], NATIVE_LIMIT_CEILING)
        self.assertEqual(prepared["config"][V2_LIMIT_KEY], NATIVE_LIMIT_CEILING + 1)
        self.control.remember_result(
            "local", "thread/start", prepared, {"thread": {"id": "live-root"}}, limit=logical_limit
        )
        await self.control.activate_hooks("local", "live-root")
        state = self.control.trees[("local", "live-root")]
        self.assertEqual(state["current"], 2)
        self.assertEqual(state["nativeLimit"], NATIVE_LIMIT_CEILING)
        self.assertTrue(state["hooksActive"])

        self.control.loaded_tree = AsyncMock(
            return_value={
                "live-root": {"id": "live-root", "status": {"type": "active"}},
                "child-1": {"id": "child-1", "status": {"type": "active"}},
                "child-2": {"id": "child-2", "status": {"type": "active"}},
            }
        )
        self.control._switch = AsyncMock()
        await self.control.set_limit("local", "live-root", 5)

        self.assertEqual((state["current"], state["target"], state["phase"]), (5, 5, "normal"))
        self.assertFalse(self.control.settings("local", "live-root")["agentLimitPending"])
        self.control._switch.assert_not_awaited()
        rpc_methods = [call.args[1] for call in self.service.rpc.call_args_list]
        self.assertNotIn("thread/goal/set", rpc_methods)
        inject_calls = [
            call.args[2]
            for call in self.service.rpc.call_args_list
            if call.args[1] == "thread/inject_items"
        ]
        self.assertEqual(len(inject_calls), 1)
        injected_text = inject_calls[0]["items"][0]["content"][0]["text"]
        self.assertIn("current subagent limit=5; requested limit=5", injected_text)

    async def test_increase_above_native_ceiling_or_without_hooks_waits_for_idle_switch(self):
        self.service.demo = False
        self.service.runtime = SimpleNamespace(status={"local": {"status": "connected"}})
        self.service.read_goal.return_value = {"goal": {"status": "active"}}
        self.control.loaded_tree = AsyncMock(
            return_value={"root": {"id": "root", "status": {"type": "active"}}}
        )
        self.control.schedule = Mock()

        # Legacy / adopted session with small nativeLimit and hooksActive=False falls back to switch.
        self.state.update(
            current=3, target=3, phase="normal", members=[], nativeLimit=3, hooksActive=False
        )
        await self.control.set_limit(*self.key, 6)
        self.assertEqual((self.state["current"], self.state["target"]), (3, 6))
        self.assertTrue(self.control.settings(*self.key)["agentLimitPending"])
        self.assertTrue(self.state["switchGoal"])

        # Hook-active session exceeding native ceiling also waits for idle switch.
        self.state.update(
            current=3,
            target=3,
            phase="normal",
            members=[],
            nativeLimit=NATIVE_LIMIT_CEILING,
            hooksActive=True,
        )
        self.state.pop("switchGoal", None)
        await self.control.set_limit(*self.key, NATIVE_LIMIT_CEILING + 10)
        self.assertEqual(
            (self.state["current"], self.state["target"]), (3, NATIVE_LIMIT_CEILING + 10)
        )
        self.assertTrue(self.control.settings(*self.key)["agentLimitPending"])
        self.assertTrue(self.state["switchGoal"])

    async def test_hook_enforces_soft_limit_for_parallel_spawns_wakes_and_live_increase(self):
        self.state.update(
            current=2,
            target=2,
            override=2,
            targetOverride=2,
            phase="normal",
            members=[],
            nativeLimit=NATIVE_LIMIT_CEILING,
            hooksActive=True,
        )
        tree = {
            "root": {"id": "root", "status": {"type": "active"}},
            "child-idle": {
                "id": "child-idle",
                "parentThreadId": "root",
                "source": {
                    "subAgent": {
                        "thread_spawn": {
                            "parent_thread_id": "root",
                            "agent_path": "/root/idle_worker",
                        }
                    }
                },
                "status": {"type": "idle"},
            },
        }
        self.control.loaded_tree = AsyncMock(side_effect=lambda key: dict(tree))

        # Three parallel spawn_agent PreToolUse calls with limit=2: first two pass, third denied.
        first = await self.control.hook(*self.key, "PreToolUse", "collaboration.spawn_agent")
        second = await self.control.hook(*self.key, "PreToolUse", "collaboration.spawn_agent")
        third = await self.control.hook(*self.key, "PreToolUse", "collaboration.spawn_agent")
        self.assertEqual(first, {})
        self.assertEqual(second, {})
        self.assertEqual(third["hookSpecificOutput"]["permissionDecision"], "deny")

        # SubagentStart for the two reserved children succeeds without double counting; 3rd is denied.
        self.control.parents[("local", "c1")] = "root"
        self.control.parents[("local", "c2")] = "root"
        self.control.parents[("local", "c3")] = "root"
        self.assertEqual(await self.control.hook("local", "c1", "SubagentStart"), {})
        self.assertEqual(await self.control.hook("local", "c2", "SubagentStart"), {})
        denied_start = await self.control.hook("local", "c3", "SubagentStart")
        self.assertFalse(denied_start["continue"])

        # Once c1 and c2 are active in loaded_tree:
        tree["c1"] = {
            "id": "c1",
            "parentThreadId": "root",
            "source": {
                "subAgent": {
                    "thread_spawn": {"parent_thread_id": "root", "agent_path": "/root/worker_1"}
                }
            },
            "status": {"type": "active"},
        }
        tree["c2"] = {
            "id": "c2",
            "parentThreadId": "root",
            "source": {
                "subAgent": {
                    "thread_spawn": {"parent_thread_id": "root", "agent_path": "/root/worker_2"}
                }
            },
            "status": {"type": "active"},
        }
        # Followup to an already-active subagent is allowed even at the limit.
        active_followup = await self.control.hook(
            *self.key,
            "PreToolUse",
            "collaboration.followup_task",
            {"target": "worker_1", "message": "status"},
        )
        self.assertEqual(active_followup, {})
        # Followup to an idle subagent is denied while at the limit.
        idle_followup = await self.control.hook(
            *self.key,
            "PreToolUse",
            "collaboration.followup_task",
            {"target": "idle_worker", "message": "wake up"},
        )
        self.assertEqual(idle_followup["hookSpecificOutput"]["permissionDecision"], "deny")

        # Raising the limit while running takes effect immediately for both spawn and wake.
        await self.control.set_limit(*self.key, 4)
        self.assertEqual(self.state["current"], 4)
        self.assertEqual(
            await self.control.hook(*self.key, "PreToolUse", "collaboration.spawn_agent"), {}
        )
        self.assertEqual(
            await self.control.hook(
                *self.key,
                "PreToolUse",
                "collaboration.followup_task",
                {"target": "idle_worker", "message": "wake up"},
            ),
            {},
        )
        # Fifth concurrent slot is denied again.
        denied_fifth = await self.control.hook(*self.key, "PreToolUse", "collaboration.spawn_agent")
        self.assertEqual(denied_fifth["hookSpecificOutput"]["permissionDecision"], "deny")

    async def test_reduction_and_handoff_skip_runtime_switch_when_hooks_active(self):
        self.state.update(
            current=4,
            target=4,
            override=4,
            targetOverride=4,
            phase="normal",
            members=[],
            nativeLimit=NATIVE_LIMIT_CEILING,
            hooksActive=True,
        )
        tree = {"root": {"id": "root", "status": {"type": "active"}}}
        self.control.loaded_tree = AsyncMock(side_effect=lambda key: dict(tree))
        self.control._switch = AsyncMock()

        # Without existing members, reduction applies immediately without runtime switch.
        await self.control.set_limit(*self.key, 2)
        self.assertEqual(
            (self.state["current"], self.state["target"], self.state["phase"]), (2, 2, "normal")
        )
        self.control._switch.assert_not_awaited()

        # With existing members, reduction still enters draining and applies without _switch once idle.
        self.state["members"] = ["child"]
        tree["child"] = {"id": "child", "status": {"type": "active"}}
        await self.control.set_limit(*self.key, 1)
        self.assertEqual(
            (self.state["current"], self.state["target"], self.state["phase"]), (2, 1, "draining")
        )
        await self.control.complete(*self.key)
        tree["root"]["status"] = {"type": "idle"}
        tree["child"]["status"] = {"type": "idle"}
        await asyncio.wait_for(self.control.tasks[self.key], 2)
        self.assertEqual(
            (self.state["current"], self.state["target"], self.state["phase"]), (1, 1, "normal")
        )
        self.control._switch.assert_not_awaited()

    async def test_managed_config_never_mutates_reserved_spawn_agent_schema(self):
        self.service.nexus_url = "http://127.0.0.1:8765"
        self.service.machine = Mock(return_value={"transport": "local"})
        self.service.runtime = SimpleNamespace(status={"local": {"version": "0.180.0"}})
        cfg = self.control._managed_config("local", {}, {EXPOSE_SERVICE_TIER_KEY: True}, 3)
        self.assertNotIn(EXPOSE_SERVICE_TIER_KEY, cfg)
        self.assertNotIn(
            EXPOSE_SERVICE_TIER_KEY,
            self.control._runtime_config({EXPOSE_SERVICE_TIER_KEY: True, LIMIT_KEY: 64}),
        )

    async def test_reload_runs_immediately_when_idle_and_queues_when_busy(self):
        self.state.update(
            current=4,
            target=4,
            override=4,
            targetOverride=4,
            phase="normal",
            members=[],
            nativeLimit=NATIVE_LIMIT_CEILING,
            hooksActive=True,
            config={LIMIT_KEY: NATIVE_LIMIT_CEILING, EXPOSE_SERVICE_TIER_KEY: True},
        )
        # Busy tree queues reloadPending until idle, then performs a real runtime switch.
        tree = {"root": {"id": "root", "status": {"type": "active"}}}
        self.control.loaded_tree = AsyncMock(side_effect=lambda key: dict(tree))
        self.service.rpc = AsyncMock(return_value={})
        queued = await self.control.reload(*self.key)
        self.assertTrue(queued["agentLimitPending"])
        self.assertTrue(queued["agentControl"]["reloadPending"])
        self.service.rpc.assert_not_awaited()

        tree["root"]["status"] = {"type": "idle"}
        await asyncio.wait_for(self.control.tasks[self.key], 2)
        self.assertFalse(self.control.settings(*self.key)["agentControl"]["reloadPending"])
        resume_calls = [
            call.args[2]
            for call in self.service.rpc.call_args_list
            if call.args[1] == "thread/resume"
        ]
        self.assertEqual(len(resume_calls), 1)
        self.assertNotIn(EXPOSE_SERVICE_TIER_KEY, resume_calls[0]["config"])

        # Idle tree reloads synchronously without leaving reloadPending set.
        self.service.rpc.reset_mock()
        done = await self.control.reload(*self.key)
        self.assertFalse(done["agentControl"]["reloadPending"])
        self.assertTrue(
            any(call.args[1] == "thread/resume" for call in self.service.rpc.call_args_list)
        )
        with self.assertRaisesRegex(NexusError, "主代理"):
            await self.control.reload("local", "child")

    async def test_subagent_service_tier_defaults_and_honors_spawn_and_manual_overrides(self):
        self.state.update(
            current=4,
            target=4,
            override=4,
            targetOverride=4,
            phase="normal",
            members=[],
            nativeLimit=NATIVE_LIMIT_CEILING,
            hooksActive=True,
        )
        self.service.tool_context = SimpleNamespace(has_proxy=lambda m, t: True)
        self.control.loaded_tree = AsyncMock(
            return_value={"root": {"id": "root", "status": {"type": "active"}}}
        )

        # Spawn without explicit service_tier -> defaults to "default".
        self.assertEqual(
            await self.control.hook(
                *self.key,
                "PreToolUse",
                "collaboration.spawn_agent",
                {"task_name": "worker_plain", "message": "do work"},
            ),
            {},
        )
        await self.control.native_event(
            "local",
            "thread/started",
            {
                "thread": {
                    "id": "child-plain",
                    "source": {
                        "subAgent": {
                            "thread_spawn": {
                                "parent_thread_id": "root",
                                "agent_path": "/root/worker_plain",
                            }
                        }
                    },
                }
            },
        )
        self.assertEqual(self.control.settings("local", "child-plain")["serviceTier"], "default")

        # Spawn with explicit service_tier="priority" -> honors root agent's choice.
        self.assertEqual(
            await self.control.hook(
                *self.key,
                "PreToolUse",
                "collaboration.spawn_agent",
                {"task_name": "worker_fast", "message": "urgent", "service_tier": "priority"},
            ),
            {},
        )
        await self.control.native_event(
            "local",
            "thread/started",
            {
                "thread": {
                    "id": "child-fast",
                    "source": {
                        "subAgent": {
                            "thread_spawn": {
                                "parent_thread_id": "root",
                                "agent_path": "/root/worker_fast",
                            }
                        }
                    },
                }
            },
        )
        self.assertEqual(self.control.settings("local", "child-fast")["serviceTier"], "priority")

        # Manual override in Nexus updates either subagent immediately and persists.
        await self.control.update_subagent_settings(
            "local", "child-plain", {"serviceTier": "priority"}, single=True
        )
        self.assertEqual(self.control.settings("local", "child-plain")["serviceTier"], "priority")
        await self.control.update_subagent_settings(
            "local", "child-fast", {"serviceTier": "default"}, single=True
        )
        self.assertEqual(self.control.settings("local", "child-fast")["serviceTier"], "default")
        # Root thread itself does not get forced into subagent default.
        self.assertNotIn("serviceTier", self.control.settings("local", "root"))
