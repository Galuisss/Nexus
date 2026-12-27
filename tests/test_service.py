import asyncio
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx

from nexus.app import create_app
from nexus.core import NexusError, SessionService
from nexus.store import Store


class EventTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.service = SessionService(Path(self.directory.name))
        self.service.loop = asyncio.get_running_loop()
        self.service.worker = asyncio.create_task(self.service._dispatch())
        watch = patch.object(self.service.history_watch, "start")
        watch.start()
        self.addCleanup(watch.stop)

    async def asyncTearDown(self):
        await self.service.close()
        self.directory.cleanup()

    async def test_switching_tree_returns_cached_state_without_resubscribing(self):
        key = ("local", "switching-thread")
        state = self.service.agent_limits._initial(3, 3, {})
        state.update(target=1, targetOverride=1, phase="switching")
        self.service.agent_limits._save(key, state)
        self.service.sessions.thread_details[key] = {
            "id": key[1],
            "cwd": "/project",
            "status": {"type": "idle"},
        }
        self.service.sessions.thread_settings[key] = {"model": "saved-model", "summary": "auto"}
        with patch.object(self.service, "rpc", new=AsyncMock()) as rpc:
            result = await self.service.thread_state(*key)
        rpc.assert_not_called()
        self.assertEqual(result["thread"]["id"], key[1])
        self.assertEqual(result["settings"]["model"], "saved-model")
        self.assertEqual(result["settings"]["agentControl"]["phase"], "switching")
        self.assertEqual(result["settings"]["effectiveMaxSubagents"], 3)

    async def test_update_thread_settings_reports_active_turn_for_live_subagent_increase(self):
        key = ("local", "live-limit-thread")
        state = self.service.agent_limits._initial(
            2,
            2,
            {"agents.max_concurrent_threads_per_session": 64},
            native_limit=64,
            hooks_active=True,
        )
        self.service.agent_limits._save(key, state)
        self.service.sessions.thread_details[key] = {
            "id": key[1],
            "cwd": "/project",
            "status": {"type": "active"},
        }
        self.service.sessions.thread_settings[key] = {"model": "saved-model", "summary": "auto"}
        with (
            patch.object(
                self.service.agent_limits,
                "loaded_tree",
                new=AsyncMock(return_value={key[1]: {"id": key[1], "status": {"type": "active"}}}),
            ),
            patch.object(self.service, "rpc", new=AsyncMock(return_value={})),
            patch.object(
                self.service,
                "thread_state",
                new=AsyncMock(
                    side_effect=lambda m, t: {
                        "thread": self.service.sessions.thread_details[(m, t)],
                        "settings": {
                            **self.service.sessions.thread_settings[(m, t)],
                            **self.service.agent_limits.settings(m, t),
                        },
                    }
                ),
            ),
        ):
            live = await self.service.update_thread_settings(*key, {"maxSubagents": 6})
            self.assertEqual(live["appliesTo"], "activeTurn")
            self.assertEqual(live["settings"]["effectiveMaxSubagents"], 6)
            self.assertFalse(live["settings"]["agentLimitPending"])

            pending = await self.service.update_thread_settings(*key, {"maxSubagents": 80})
            self.assertEqual(pending["appliesTo"], "whenIdle")
            self.assertEqual(pending["settings"]["effectiveMaxSubagents"], 6)
            self.assertTrue(pending["settings"]["agentLimitPending"])

    async def test_update_thread_settings_updates_proxied_subagent_service_tier_live(self):
        root_key = ("local", "root-proxied")
        sub_key = ("local", "sub-proxied")
        state = self.service.agent_limits._initial(
            4,
            4,
            {"agents.max_concurrent_threads_per_session": 64},
            native_limit=64,
            hooks_active=True,
        )
        state["members"] = ["sub-proxied"]
        self.service.agent_limits._save(root_key, state)
        self.service.agent_limits.parents[sub_key] = "root-proxied"
        self.service.tool_context.create(
            "local",
            {
                "upstream": "https://chatgpt.com/backend-api/codex",
                "originProvider": "openai",
                "mode": "passthrough",
            },
            thread="root-proxied",
        )
        self.service.sessions.thread_details[sub_key] = {
            "id": "sub-proxied",
            "cwd": "/project",
            "status": {"type": "active"},
            "source": {"subAgent": {"thread_spawn": {"parent_thread_id": "root-proxied"}}},
        }
        self.service.sessions.thread_settings[sub_key] = {
            "model": "gpt-6.3-astra",
            "serviceTier": "priority",
        }
        with (
            patch.object(self.service, "rpc", new=AsyncMock()) as rpc,
            patch.object(
                self.service,
                "thread_state",
                new=AsyncMock(
                    side_effect=lambda m, t: {
                        "thread": self.service.sessions.thread_details[(m, t)],
                        "settings": {
                            **self.service.sessions.thread_settings[(m, t)],
                            **self.service.agent_limits.settings(m, t),
                        },
                    }
                ),
            ),
        ):
            updated = await self.service.update_thread_settings(
                *sub_key, {"serviceTier": "priority"}, save_defaults=["serviceTier"]
            )
            self.assertEqual(updated["appliesTo"], "activeTurn")
            self.assertEqual(updated["settings"]["serviceTier"], "priority")
            rpc.assert_not_awaited()
            self.assertNotIn("sessionDefaults", self.service.store.data)

            reset = await self.service.update_thread_settings(
                *sub_key, {"serviceTier": "default"}, save_defaults=["serviceTier"]
            )
            self.assertEqual(reset["appliesTo"], "activeTurn")
            self.assertEqual(reset["settings"]["serviceTier"], "default")
            rpc.assert_not_awaited()

    async def consumed(self, source):
        self.service._enqueue("notification", "local", source, ("check/end", {}))
        async with asyncio.timeout(2):
            while not any(event["method"] == "check/end" for event in self.service.events.history):
                await asyncio.sleep(0)

    async def test_stop_goal_pauses_before_interrupting_the_current_turn(self):
        order = []

        async def rpc(machine, method, params):
            order.append(method)
            self.assertEqual(params["origin"], "user")
            return {"goal": {"status": "paused"}}

        async def active(machine, thread):
            order.append("active-turn")
            return "turn"

        async def interrupt(machine, thread, turn):
            order.append("interrupt")

        with (
            patch.object(self.service, "rpc", side_effect=rpc),
            patch.object(self.service, "active_turn_id", side_effect=active),
            patch.object(self.service, "interrupt", side_effect=interrupt),
        ):
            result = await self.service.stop_goal("local", "thread")
        self.assertEqual(order, ["thread/goal/set", "active-turn", "interrupt"])
        self.assertEqual(result["goal"]["status"], "paused")

    async def test_goal_update_preserves_null_budget_and_mutation_origin(self):
        for origin in ("user", "automatic"):
            with (
                patch.object(self.service, "thread_state", return_value={"thread": {}}),
                patch.object(self.service, "rpc", return_value={"goal": {}}) as rpc,
            ):
                await self.service.update_goal(
                    "local", "thread", {"status": "active", "tokenBudget": None, "origin": origin}
                )
            rpc.assert_awaited_once_with(
                "local",
                "thread/goal/set",
                {"threadId": "thread", "status": "active", "tokenBudget": None, "origin": origin},
            )

    async def test_goal_events_and_snapshots_keep_native_usage(self):
        state = self.service.sessions
        state.thread_details[("local", "thread")] = {"id": "thread"}
        goal = {"objective": "optimize", "status": "blocked", "tokensUsed": 5553}
        state.apply("local", "thread/goal/updated", {"threadId": "thread", "goal": goal})
        snapshot = await self.service._snapshot_result("local", "thread", {"data": []})
        self.assertEqual(snapshot["goal"], goal)
        self.assertTrue(snapshot["goalSupported"])
        state.apply("local", "thread/goal/cleared", {"threadId": "thread"})
        self.assertIsNone(state.goals[("local", "thread")])
        self.assertEqual(snapshot["goal"]["tokensUsed"], 5553)

    async def test_bootstrap_thread_metadata_unwraps_goal_and_skips_empty_goal(self):
        self.service.sessions.thread_details[("local", "empty")] = {"id": "empty"}
        with (
            patch.object(self.service, "rpc", return_value={}),
            patch.object(self.service, "read_goal", return_value={"goal": None}),
        ):
            await self.service._bootstrap_thread_metadata("local", "empty")
        goal_events = [
            event
            for event in self.service.events.history
            if event["method"] == "thread/goal/updated"
        ]
        self.assertEqual(goal_events, [])

        goal = {"objective": "optimize", "status": "active", "tokensUsed": 120}
        self.service.sessions.thread_details[("local", "active")] = {"id": "active"}
        with (
            patch.object(self.service, "rpc", return_value={}),
            patch.object(self.service, "read_goal", return_value={"goal": goal}),
        ):
            await self.service._bootstrap_thread_metadata("local", "active")
        goal_events = [
            event
            for event in self.service.events.history
            if event["method"] == "thread/goal/updated"
        ]
        self.assertEqual(len(goal_events), 1)
        self.assertEqual(goal_events[0]["params"], {"threadId": "active", "goal": goal})

    async def test_retry_snapshot_survives_tool_output_and_clears_on_recovery(self):
        state = self.service.sessions
        state.thread_details[("local", "thread")] = {"id": "thread", "status": {"type": "active"}}
        failure = {"threadId": "thread", "turnId": "turn", "error": {"statusCode": 504}}
        await self.service._notification("local", "nexus/upstream/changed", failure)
        await self.service._notification(
            "local", "error", {"threadId": "thread", "turnId": "turn", "willRetry": True}
        )
        await self.service._notification(
            "local",
            "item/commandExecution/outputDelta",
            {"threadId": "thread", "turnId": "turn", "itemId": "cmd", "delta": "output"},
        )
        snapshot = await self.service._snapshot_result("local", "thread", {"data": []})
        self.assertEqual(snapshot["retrying"], {"turnId": "turn", "statusCode": 504})
        await self.service._notification(
            "local", "nexus/upstream/changed", {**failure, "error": None}
        )
        recovered = await self.service._snapshot_result("local", "thread", {"data": []})
        self.assertIsNone(recovered["retrying"])
        self.assertEqual(snapshot["retrying"]["statusCode"], 504)
        for method, params in (
            ("thread/status/changed", {"status": {"type": "idle"}}),
            ("thread/closed", {}),
            ("item/agentMessage/delta", {"turnId": "turn", "itemId": "reply", "delta": "text"}),
        ):
            state.apply("local", "nexus/upstream/changed", failure)
            state.apply("local", method, {"threadId": "thread", **params})
            self.assertNotIn(("local", "thread"), state.retrying_turns)

    async def test_machine_metadata_and_equivalent_settings_preserve_connection(self):
        service = self.service
        machine = service.machine("local")
        connection = SimpleNamespace(close=AsyncMock())
        service.runtime.connections["local"] = connection
        service.runtime.status["local"] = {"status": "connected"}
        service.runtime.wanted.add("local")
        service.sessions.active_turns[("local", "thread")] = "turn"
        for settings in (
            {},
            {"name": "renamed"},
            {"id": "ignored"},
            {"codexBin": "codex", "connection": "daemon", "env": {}},
            {"host": "unused", "user": "unused", "port": 2222},
        ):
            with self.subTest(settings=settings):
                result = await service.update_machine("local", settings)
                self.assertEqual(result["status"], "connected")
                self.assertEqual(result["id"], "local")
        machine.update(transport="ssh", host="host", user=None, port=None, codexBin="")
        result = await service.update_machine(
            "local", {"user": "", "port": 22, "codexBin": "codex"}
        )
        self.assertEqual(result["status"], "connected")
        result = await service.update_machine("local", {"port": "22"})
        self.assertEqual(result["status"], "connected")
        self.assertIs(service.runtime.connections["local"], connection)
        self.assertIn("local", service.runtime.wanted)
        self.assertEqual(service.sessions.active_turns[("local", "thread")], "turn")
        connection.close.assert_not_awaited()
        self.assertEqual(Store(Path(self.directory.name)).machines[0]["name"], "renamed")

    async def test_changed_runtime_settings_use_existing_disconnect(self):
        service = self.service
        baseline = {
            "transport": "ssh",
            "host": "host",
            "user": "user",
            "port": 22,
            "codexBin": "codex",
            "connection": "daemon",
            "env": {},
        }
        for key, value in (
            ("transport", "local"),
            ("host", "other"),
            ("user", "other"),
            ("port", 2222),
            ("codexBin", "/opt/codex"),
            ("connection", "spawn"),
            ("env", {"CODEX_HOME": "/tmp/codex"}),
        ):
            with self.subTest(setting=key):
                service.machine("local").update(baseline)
                connection = SimpleNamespace(close=AsyncMock())
                service.runtime.connections["local"] = connection
                service.runtime.status["local"] = {"status": "connected"}
                service.runtime.wanted.add("local")
                result = await service.update_machine("local", {key: value})
                self.assertEqual(result["status"], "disconnected")
                self.assertEqual(result[key], value)
                connection.close.assert_awaited_once()
                self.assertNotIn("local", service.runtime.connections)
                self.assertNotIn("local", service.runtime.wanted)
                self.assertEqual(Store(Path(self.directory.name)).machines[0][key], value)

    async def test_project_list_replacement_persists_and_updates_search_without_disconnecting(self):
        service = self.service
        new_project = str(Path(self.directory.name) / "new")
        Path(new_project).mkdir()
        machine = service.machine("local")
        machine.update(projects=["/old", "/keep"], projectActivity={"/old": 10, "/keep": 20})
        connection = SimpleNamespace(close=AsyncMock())
        service.runtime.connections["local"] = connection
        service.runtime.status["local"] = {"status": "connected"}
        with patch.object(service.search_sync, "wake") as wake:
            result = await service.update_machine("local", {"projects": ["/keep", new_project]})
            self.assertEqual(result["projects"], ["/keep", new_project])
            self.assertEqual(result["projectActivity"], {"/keep": 20})
            self.assertEqual(result["status"], "connected")
            self.assertEqual(Store(Path(self.directory.name)).machines[0], machine)
            event = service.events.history[-1]
            self.assertEqual(event["method"], "nexus/machine/updated")
            self.assertEqual(event["params"]["machine"], result)
            wake.assert_called_once_with("local")
            await service.update_machine("local", {"projects": ["/keep", new_project]})
            wake.assert_called_once_with("local")
        connection.close.assert_not_awaited()

    async def test_stale_connection_notifications_and_requests_are_discarded(self):
        old = SimpleNamespace(close=AsyncMock())
        current = SimpleNamespace(close=AsyncMock())
        self.service.runtime.connections["local"] = current
        self.service._enqueue(
            "notification",
            "local",
            old,
            ("turn/started", {"threadId": "thread", "turn": {"id": "old"}}),
        )
        self.service._enqueue(
            "request",
            "local",
            old,
            {"id": 1, "method": "approval", "params": {"threadId": "thread"}},
        )
        await self.consumed(current)
        self.assertFalse(self.service.sessions.active_turns)
        self.assertFalse(self.service.pending_requests)
        self.assertEqual(self.service.health()["status"], "ok")

    async def test_deleted_machine_completion_does_not_stop_other_events(self):
        old = SimpleNamespace(close=AsyncMock())
        self.service.runtime.connections["local"] = old
        await self.service.remove_machine("local")
        self.service._enqueue(
            "notification",
            "local",
            old,
            (
                "turn/completed",
                {"threadId": "thread", "turn": {"id": "turn", "status": "completed"}},
            ),
        )
        other = await self.service.add_machine({"transport": "local", "name": "other"})
        source = SimpleNamespace(close=AsyncMock())
        self.service.runtime.connections[other["id"]] = source
        self.service._enqueue(
            "notification",
            other["id"],
            source,
            ("turn/started", {"threadId": "thread", "turn": {"id": "new"}}),
        )
        async with asyncio.timeout(2):
            while not self.service.sessions.active_turns:
                await asyncio.sleep(0)
        self.assertEqual(self.service.sessions.active_turns[(other["id"], "thread")], "new")
        self.assertEqual(self.service.health()["status"], "ok")

    async def test_handler_error_publishes_resync_and_continues(self):
        source = SimpleNamespace(close=AsyncMock())
        self.service.runtime.connections["local"] = source
        with self.assertLogs("nexus.core", level="ERROR"):
            self.service._enqueue("notification", "local", source, ("item/started", {}))
            await self.consumed(source)
        self.assertIn("nexus/resync", [event["method"] for event in self.service.events.history])
        self.assertEqual(self.service.health()["status"], "ok")

    async def test_delete_clears_search_work_without_scheduling_another_read(self):
        service = self.service
        thread = {"id": "deleted", "cwd": "/project", "name": "side", "threadSource": "nexus-side"}
        key = ("local", thread["id"])
        for notify in (True, False):
            with self.subTest(native_notification=notify):

                async def rpc(method, params, *, on_response):
                    self.assertEqual(method, "thread/delete")
                    if notify:
                        service._enqueue(
                            "notification", "local", source, ("thread/deleted", params)
                        )
                    on_response({})
                    return {}

                source = SimpleNamespace(rpc=rpc, close=AsyncMock())
                service.runtime.connections["local"] = source
                service.runtime.status["local"] = {"status": "connected"}
                service.sessions.remember_thread("local", thread)
                service.search_index.remember("local", [thread])
                for pending in (
                    service.search_sync.dirty,
                    service.search_sync.content,
                    service.search_sync.rebuild,
                    service.search_sync.external,
                ):
                    pending["local"].add(thread["id"])

                with patch.object(service.search_sync, "wake") as wake:
                    await service.rpc("local", "thread/delete", {"threadId": thread["id"]})
                    wake.assert_not_called()

                self.assertNotIn(key, service.sessions.thread_details)
                self.assertEqual(
                    service.search_index.query("side", "title", [("local", "/project")])["data"], []
                )
                for pending in (
                    service.search_sync.dirty,
                    service.search_sync.content,
                    service.search_sync.rebuild,
                    service.search_sync.external,
                ):
                    self.assertNotIn(thread["id"], pending["local"])

    async def test_reconnect_restores_observers_and_manual_disconnect_cancels_retry(self):
        service = self.service
        connection = SimpleNamespace(connect=AsyncMock(), close=AsyncMock(), version="0.169.0")
        with (
            patch("nexus.connections.RuntimeConnection", return_value=connection),
            patch.object(service, "_restore_observers", new_callable=AsyncMock) as restore,
            patch.object(service, "_start_project_index"),
            patch.object(service.search_sync, "wake"),
        ):
            await service.connect_machine("local")
            service.sessions.active_turns[("local", "thread")] = "turn"
            await service.runtime.disconnected("local", connection, "lost")
            self.assertEqual(service.sessions.recovering_turns[("local", "thread")], "turn")
            await service.connect_machine("local")
            self.assertEqual(restore.await_count, 2)
            await service.disconnect_machine("local")
            self.assertNotIn("local", service.runtime.reconnect_tasks)
            self.assertNotIn("local", service.runtime.wanted)
            self.assertEqual(service.runtime.status["local"]["status"], "disconnected")

    async def test_pending_agent_switch_recovers_after_machine_connection_is_ready(self):
        service = self.service
        key = ("local", "thread")
        state = service.agent_limits._initial(3, 3, {})
        state.update(target=5, targetOverride=5, phase="switching")
        service.agent_limits._save(key, state)
        connection = SimpleNamespace(
            connect=AsyncMock(), close=AsyncMock(), version="0.172.0", hidden_threads=set()
        )

        async def loaded_tree(key):
            self.assertIs(service.runtime.connection(key[0]), connection)
            return {}

        async def rpc(*args):
            await service.agent_limits.native_event(
                "local", "thread/status/changed", {"threadId": key[1]}
            )
            await asyncio.sleep(0)
            return {"data": []}

        with (
            patch("nexus.connections.RuntimeConnection", return_value=connection),
            patch.object(service, "_rpc_connection", side_effect=rpc),
            patch.object(service, "_start_project_index"),
            patch.object(service.search_sync, "wake"),
            patch.object(service.agent_limits, "loaded_tree", side_effect=loaded_tree),
            patch.object(service.agent_limits, "_switch") as switch,
        ):
            await service.connect_machine("local")
            await service.agent_limits.tasks[key]
            switch.assert_awaited_once_with(key, {})

    async def test_recovery_subscribes_only_active_waiting_and_viewed_sessions(self):
        service = self.service
        service.machine("local")["projects"] = ["/project"]
        threads = {
            name: {
                "id": name,
                "cwd": "/project",
                "preview": name,
                "status": {"type": "idle"},
            }
            for name in (
                "running",
                "approval",
                "input",
                "viewed",
                "side",
                "idle",
                "closed-view",
                "subagent",
                "viewed-subagent",
                "untracked",
                "archived",
            )
        }
        threads["running"]["status"] = {"type": "active", "activeFlags": []}
        threads["approval"]["status"] = {"type": "active", "activeFlags": ["waitingOnApproval"]}
        threads["input"]["status"] = {"type": "active", "activeFlags": ["waitingOnUserInput"]}
        threads["subagent"].update(status={"type": "active"}, source={"subAgent": {}})
        threads["viewed-subagent"]["source"] = {"subAgent": {}}
        threads["untracked"].update(status={"type": "active"}, cwd="/other")
        threads["archived"].update(status={"type": "active"}, archived=True)
        resumed = []
        calls = []

        async def rpc(method, params, **kwargs):
            calls.append((method, params.get("threadId")))
            if method == "thread/loaded/list":
                return {"data": list(threads)}
            if method == "thread/read":
                return {"thread": dict(threads[params["threadId"]])}
            if method == "config/read":
                return {"config": {}}
            if method == "thread/resume":
                resumed.append(params["threadId"])
                return {"thread": dict(threads[params["threadId"]])}
            if method == "thread/turns/list":
                return {"data": []}
            self.fail(method)

        connection = SimpleNamespace(rpc=rpc, hidden_threads=set(), close=AsyncMock())
        service.runtime.connections["local"] = connection
        service.runtime.status["local"] = {"status": "connected"}

        async def ordered(machine_id, source, method, params):
            return await source.rpc(method, params)

        with service.view_threads(
            {("local", "viewed"), ("local", "side"), ("local", "viewed-subagent")}
        ):
            with service.view_threads({("local", "closed-view")}):
                pass
            with patch.object(service, "_rpc_connection", side_effect=ordered):
                await service._restore_observers("local", connection)
                self.assertEqual(
                    set(resumed),
                    {"running", "approval", "input", "viewed", "side", "viewed-subagent"},
                )
                await service.history("local", "idle")
        self.assertEqual(resumed[-1], "idle")
        discovery = calls.index(("thread/loaded/list", None))
        self.assertTrue(
            all(calls.index(("thread/resume", name)) < discovery for name in ("viewed", "side"))
        )

    async def test_warm_recovery_reconciles_finished_turn_and_drops_idle_observations(self):
        service = self.service
        service.machine("local")["projects"] = ["/project"]
        key = ("local", "finished")
        service.sessions.recovering_turns[key] = "turn"
        service.sessions.thread_details[("local", "old-idle")] = {
            "id": "old-idle",
            "status": {"type": "idle"},
        }
        connection = SimpleNamespace(hidden_threads=set(), close=AsyncMock())
        service.runtime.connections["local"] = connection
        resumed = []

        async def rpc(machine_id, source, method, params):
            if method == "thread/loaded/list":
                return {"data": ["finished", "old-idle"]}
            if method in {"thread/read", "thread/resume"}:
                if method == "thread/resume":
                    resumed.append(params["threadId"])
                return {
                    "thread": {
                        "id": params["threadId"],
                        "cwd": "/project",
                        "preview": "saved",
                        "status": {"type": "idle"},
                    }
                }
            if method == "config/read":
                return {"config": {}}
            if method == "thread/turns/list":
                return {"data": [{"id": "turn", "status": "completed", "items": []}]}
            self.fail(method)

        with patch.object(service, "_rpc_connection", side_effect=rpc):
            await service._restore_observers("local", connection)
        self.assertEqual(resumed, ["finished"])
        self.assertNotIn(key, service.sessions.recovering_turns)
        self.assertTrue(
            any(event["method"] == "turn/completed" for event in service.events.history)
        )

    async def test_event_stream_tracks_views_and_replays_from_the_last_delivered_event(self):
        from starlette.requests import Request

        app = create_app(Path(self.directory.name) / "event-stream")
        service = app.state.service
        endpoint = next(
            route.endpoint for route in app.routes if getattr(route, "path", None) == "/api/events"
        )
        first = await service.events.publish("local", "first", {})
        last = await service.events.publish("local", "last", {})
        request = Request(
            {
                "type": "http",
                "headers": [(b"last-event-id", f"{first['epoch']}:{first['id']}".encode())],
            }
        )
        response = await endpoint(request, after=0, view=["local/thread", "local/side"])
        stream = response.body_iterator
        try:
            self.assertIn("connected", await anext(stream))
            self.assertEqual(service.viewed_threads, {("local", "thread"), ("local", "side")})
            cursor = await anext(stream)
            self.assertIn(f'"id": {first["id"]}', cursor)
            replay = await anext(stream)
            self.assertIn('"method": "last"', replay)
            self.assertIn(f'"id": {last["id"]}', replay)
        finally:
            await stream.aclose()
            self.assertEqual(service.viewed_threads, set())
            await service.close()

    async def test_viewers_release_only_their_own_sessions(self):
        key = ("local", "thread")
        other = ("local", "side")
        with self.service.view_threads({key}):
            with self.service.view_threads({key, other}):
                self.assertEqual(self.service.viewed_threads, {key, other})
            self.assertEqual(self.service.viewed_threads, {key})
        self.assertEqual(self.service.viewed_threads, set())

    async def test_idle_broadcast_waits_for_demand_and_active_broadcast_starts_observation(self):
        thread = {"id": "thread", "cwd": "/project", "status": {"type": "idle"}}
        with patch.object(self.service, "_start_observer") as observe:
            await self.service._notification("local", "thread/started", {"thread": thread})
            observe.assert_not_called()
            await self.service._notification(
                "local",
                "thread/status/changed",
                {"threadId": "thread", "status": {"type": "active"}},
            )
            observe.assert_called_once_with("local", "thread")

    async def test_manual_reconnect_replaces_connection_and_preserves_turn_recovery(self):
        service = self.service
        old, new = [
            SimpleNamespace(connect=AsyncMock(), close=AsyncMock(), version="0.169.0")
            for _ in range(2)
        ]
        key = ("local", "thread")
        with (
            patch("nexus.connections.RuntimeConnection", side_effect=[old, new]),
            patch.object(service, "_restore_observers", new_callable=AsyncMock) as restore,
            patch.object(service, "_start_project_index"),
            patch.object(service.search_sync, "wake"),
        ):
            await service.connect_machine("local")
            service.sessions.active_turns[key] = "turn"
            service.sessions.observed_threads.add(key)

            result = await service.reconnect_machine("local")

            self.assertEqual(result["status"], "connected")
            self.assertIs(service.runtime.connections["local"], new)
            old.close.assert_awaited_once()
            new.connect.assert_awaited_once()
            restore.assert_awaited_with("local", new)
            self.assertEqual(service.sessions.recovering_turns[key], "turn")
            self.assertNotIn(key, service.sessions.observed_threads)
            self.assertIn("local", service.runtime.wanted)

    async def test_manual_reconnect_cancels_backoff_and_retries_after_failure(self):
        service = self.service
        failed = SimpleNamespace(
            connect=AsyncMock(side_effect=RuntimeError("offline")), close=AsyncMock()
        )
        with patch("nexus.connections.RuntimeConnection", return_value=failed):
            with self.assertRaisesRegex(RuntimeError, "offline"):
                await service.connect_machine("local")
            retry = service.runtime.reconnect_tasks["local"]
            key = ("local", "thread")
            service.sessions.recovering_turns[key] = "turn"

            with self.assertRaisesRegex(RuntimeError, "offline"):
                await service.reconnect_machine("local")

            self.assertTrue(retry.cancelled())
            self.assertIsNot(service.runtime.reconnect_tasks["local"], retry)
            self.assertEqual(failed.connect.await_count, 2)
            self.assertEqual(service.runtime.status["local"]["status"], "reconnecting")
            self.assertEqual(service.sessions.recovering_turns[key], "turn")
            self.assertIn("local", service.runtime.wanted)

    async def test_connecting_machine_lists_use_cached_sessions_without_waiting_for_connection(
        self,
    ):
        service = self.service
        service.machine("local")["projects"] = ["/project"]
        cached = {"data": [{"id": "thread", "cwd": "/project"}], "nextCursor": None}
        service.listed_threads["local"] = cached
        service.search_index.remember("local", cached["data"])
        with patch.object(service, "rpc", new_callable=AsyncMock) as rpc:
            for status in ("connecting", "reconnecting"):
                with self.subTest(status=status):
                    service.runtime.status["local"] = {"status": status}
                    self.assertEqual(await service.list_threads("local"), cached)
                    history = await service.list_threads("local", {"scope": "history"})
                    self.assertEqual([thread["id"] for thread in history["data"]], ["thread"])
            rpc.assert_not_awaited()

    async def test_concurrent_connects_share_one_attempt_and_cancelled_caller_does_not_stop_it(
        self,
    ):
        started, release = asyncio.Event(), asyncio.Event()

        async def fail():
            started.set()
            await release.wait()
            raise RuntimeError("offline")

        connection = SimpleNamespace(connect=AsyncMock(side_effect=fail), close=AsyncMock())
        with patch("nexus.connections.RuntimeConnection", return_value=connection) as factory:
            callers = [asyncio.create_task(self.service.connect_machine("local")) for _ in range(3)]
            try:
                await started.wait()
                callers[0].cancel()
                await asyncio.gather(callers[0], return_exceptions=True)
                self.assertFalse(self.service.runtime.connect_tasks["local"].done())
            finally:
                release.set()
                results = await asyncio.gather(*callers, return_exceptions=True)
            self.assertTrue(all(isinstance(result, RuntimeError) for result in results[1:]))
            factory.assert_called_once()
            connection.close.assert_awaited_once()

    async def test_connection_deadline_releases_lock_and_schedules_retry(self):
        connection = SimpleNamespace(
            connect=AsyncMock(side_effect=asyncio.Event().wait), close=AsyncMock()
        )
        with (
            patch("nexus.connections.RuntimeConnection", return_value=connection),
            patch("nexus.connections.CONNECT_TIMEOUT", 0.02),
        ):
            with self.assertRaises(NexusError) as error:
                await self.service.connect_machine("local")
        self.assertEqual(error.exception.status_code, 504)
        self.assertFalse(self.service.runtime.locks["local"].locked())
        self.assertNotIn("local", self.service.runtime.connections)
        self.assertIn("local", self.service.runtime.reconnect_tasks)
        self.assertEqual(self.service.runtime.status["local"]["error"], "连接机器超时")
        connection.close.assert_awaited_once()

    async def test_observer_recovery_can_outlast_the_connection_deadline(self):
        started, release = asyncio.Event(), asyncio.Event()
        connection = SimpleNamespace(connect=AsyncMock(), close=AsyncMock(), version="0.171.0")

        async def restore(*args):
            started.set()
            await release.wait()

        with (
            patch("nexus.connections.RuntimeConnection", return_value=connection),
            patch("nexus.connections.CONNECT_TIMEOUT", 0.02),
            patch.object(self.service, "_restore_observers", side_effect=restore),
            patch.object(self.service, "_start_project_index"),
            patch.object(self.service.search_sync, "wake"),
        ):
            caller = asyncio.create_task(self.service.connect_machine("local"))
            try:
                await started.wait()
                await asyncio.sleep(0.04)
                self.assertFalse(caller.done())
                connection.close.assert_not_awaited()
            finally:
                release.set()
                result = await caller
        self.assertEqual(result["status"], "connected")

    async def test_offline_rpc_fails_without_starting_a_connection(self):
        with patch.object(self.service, "connect_machine", new_callable=AsyncMock) as connect:
            for status in ("disconnected", "connecting", "reconnecting"):
                self.service.runtime.status["local"] = {"status": status}
                with self.assertRaises(NexusError) as error:
                    await self.service.rpc("local", "thread/loaded/list", {})
                self.assertEqual(error.exception.status_code, 503)
            connect.assert_not_awaited()

    async def test_disconnect_cancels_an_in_progress_connection(self):
        started = asyncio.Event()

        async def stall():
            started.set()
            await asyncio.Event().wait()

        connection = SimpleNamespace(connect=AsyncMock(side_effect=stall), close=AsyncMock())
        with patch("nexus.connections.RuntimeConnection", return_value=connection):
            caller = asyncio.create_task(self.service.connect_machine("local"))
            await started.wait()
            await self.service.disconnect_machine("local")
            with self.assertRaises(asyncio.CancelledError):
                await caller
        connection.close.assert_awaited_once()
        self.assertNotIn("local", self.service.runtime.connect_tasks)
        self.assertNotIn("local", self.service.runtime.reconnect_tasks)
        self.assertEqual(self.service.runtime.status["local"]["status"], "disconnected")

    async def test_session_list_has_a_deadline_for_a_connected_but_unresponsive_machine(self):
        async def stall(*args, **kwargs):
            await asyncio.Event().wait()

        self.service.machine("local")["projects"] = ["/project"]
        self.service.runtime.status["local"] = {"status": "connected"}
        connection = SimpleNamespace(rpc=AsyncMock(side_effect=stall), close=AsyncMock())
        self.service.runtime.connections["local"] = connection
        with patch("nexus.core.LIST_TIMEOUT", 0.02):
            with self.assertRaises(NexusError) as error:
                await self.service.list_threads("local")
        self.assertEqual(error.exception.status_code, 504)

    async def test_history_archive_filters_and_merged_pagination_include_unloaded_threads(self):
        self.service.machine("local")["projects"] = ["/project", "/second"]
        self.service.runtime.status["local"] = {"status": "connected"}
        rows = [
            {
                "id": str(index),
                "name": "topic",
                "preview": "saved",
                "cwd": "/second" if index % 3 == 0 else "/project",
                "updatedAt": 100 - index // 2,
                "archived": index % 3 == 1,
                "status": {"type": "notLoaded"},
            }
            for index in range(17)
        ]
        rows.extend(
            [
                {**rows[0], "id": "outside", "cwd": "/outside", "updatedAt": 200},
                {**rows[0], "id": "other-topic", "name": "other", "updatedAt": 199},
                {**rows[0], "id": "empty", "preview": "", "updatedAt": 198},
            ]
        )

        async def rpc(machine_id, method, params):
            if method == "thread/turns/list":
                self.assertEqual(params["threadId"], "empty")
                return {"data": [], "nextCursor": None}
            self.assertEqual(method, "thread/list")
            matches = sorted(
                (
                    row
                    for row in rows
                    if row["archived"] == params["archived"]
                    and row["cwd"] in params["cwd"]
                    and params["searchTerm"] in row["name"]
                ),
                key=lambda row: row["updatedAt"],
                reverse=True,
            )
            offset, limit = int(params.get("cursor") or 0), params["limit"]
            # Native metadata omits archived; Nexus adds the queried group's status.
            return {
                "data": [
                    {key: value for key, value in row.items() if key != "archived"}
                    for row in matches[offset : offset + limit]
                ],
                "nextCursor": str(offset + limit) if offset + limit < len(matches) else None,
            }

        with patch.object(self.service, "rpc", side_effect=rpc):
            for archived in (None, False, True):
                for cwd in (None, "/second"):
                    with self.subTest(archived=archived, cwd=cwd):
                        params = {
                            "scope": "history",
                            "sortKey": "updated_at",
                            "archived": archived,
                            "searchTerm": "topic",
                            "cwd": cwd,
                        }
                        actual, cursor = [], None
                        for page_number in range(20):
                            limit = (3, 1, 5)[page_number % 3]
                            page = await self.service.list_threads(
                                "local", {**params, "limit": limit, "cursor": cursor}
                            )
                            self.assertLessEqual(len(page["data"]), limit)
                            actual.extend(page["data"])
                            cursor = page["nextCursor"]
                            if cursor is None:
                                break
                        else:
                            self.fail("History pagination did not terminate")
                        expected = [
                            row
                            for row in rows[:17]
                            if (archived is None or row["archived"] == archived)
                            and (cwd is None or row["cwd"] == cwd)
                        ]
                        self.assertCountEqual(
                            [row["id"] for row in actual], [row["id"] for row in expected]
                        )
                        self.assertEqual(
                            [row["updatedAt"] for row in actual],
                            sorted((row["updatedAt"] for row in expected), reverse=True),
                        )
                        self.assertEqual(
                            {row["id"]: row["archived"] for row in actual},
                            {row["id"]: row["archived"] for row in expected},
                        )

    async def test_history_uses_indexed_completion_order(self):
        self.service.machine("local")["projects"] = ["/project"]
        self.service.search_index.remember(
            "local",
            [
                {
                    "id": "finished",
                    "cwd": "/project",
                    "recencyAt": 100,
                    "updatedAt": 900,
                    "lastCompletedAt": 300,
                },
                {"id": "prompt", "cwd": "/project", "recencyAt": 200, "updatedAt": 800},
                {"id": "resumed", "cwd": "/project", "recencyAt": 50, "updatedAt": 1000},
            ],
        )
        with patch.object(self.service, "rpc", new_callable=AsyncMock) as rpc:
            first = await self.service.list_threads("local", {"scope": "history", "limit": 1})
            second = await self.service.list_threads(
                "local", {"scope": "history", "limit": 1, "cursor": first["nextCursor"]}
            )
            rpc.assert_not_called()
        self.assertEqual(first["data"][0]["id"], "finished")
        self.assertEqual(second["data"][0]["id"], "prompt")
        self.assertEqual(self.service.machine("local")["projectActivity"], {"/project": 300})

    async def test_loaded_scope_applies_archive_filter_without_reading_history(self):
        self.service.machine("local")["projects"] = ["/project"]
        self.service.runtime.connections["local"] = SimpleNamespace(
            hidden_threads=set(), close=AsyncMock()
        )
        thread = {"id": "loaded", "cwd": "/project", "preview": "saved", "archived": False}

        async def rpc(machine_id, method, params):
            if method == "thread/loaded/list":
                return {"data": [thread["id"]]}
            self.assertEqual(method, "thread/read")
            return {"thread": dict(thread)}

        with patch.object(self.service, "rpc", side_effect=rpc):
            for status in ("connected", "reconnecting"):
                self.service.runtime.status["local"] = {"status": status}
                for archived in (None, False, True):
                    with self.subTest(status=status, archived=archived):
                        result = await self.service.list_threads(
                            "local", {"scope": "loaded", "archived": archived}
                        )
                        self.assertEqual(
                            [row["id"] for row in result["data"]], [] if archived else ["loaded"]
                        )
                        self.assertIsNone(result["nextCursor"])

    async def test_health_endpoint_reports_stopped_worker(self):
        with tempfile.TemporaryDirectory() as directory:
            app = create_app(Path(directory))
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:8765"
            ) as client:
                response = await client.get("/api/health")
            self.assertEqual(response.status_code, 503)
            self.assertEqual(response.json()["eventWorker"], "stopped")
            app.state.service.database.close()

    async def test_wait_catches_completion_during_initial_history_read(self):
        thread = {"id": "thread", "status": {"type": "active"}}
        running = {"id": "turn", "status": "inProgress", "items": []}
        done = {**running, "status": "completed"}
        calls = 0

        async def history(*args):
            nonlocal calls
            calls += 1
            if calls == 1:
                thread["status"] = {"type": "idle"}
                await self.service.events.publish(
                    "local", "turn/completed", {"threadId": "thread", "turn": done}
                )
                return {"data": [running], "nextCursor": None}
            return {"data": [done], "nextCursor": None}

        with (
            patch.object(self.service, "thread_state", new_callable=AsyncMock),
            patch.object(
                self.service,
                "read_thread",
                new_callable=AsyncMock,
                side_effect=lambda *args: {"thread": dict(thread)},
            ),
            patch.object(self.service, "history", side_effect=history),
        ):
            result = await self.service.wait_for_thread("local", "thread", 1, "turn")
        self.assertEqual(result["reason"], "turn_completed")
        self.assertEqual(result["turn"], done)
        self.assertEqual(calls, 2)

    async def test_wait_timeout_does_not_repeat_reads(self):
        with (
            patch.object(self.service, "thread_state", new_callable=AsyncMock),
            patch.object(
                self.service,
                "read_thread",
                new_callable=AsyncMock,
                return_value={"thread": {"status": {"type": "active"}}},
            ) as read,
        ):
            result = await self.service.wait_for_thread("local", "thread", 0.03)
        self.assertEqual(result["reason"], "timeout")
        read.assert_awaited_once()

    async def test_snapshot_cursor_precedes_following_deltas(self):
        service = self.service
        result = {
            "thread": {"id": "thread", "cwd": "/project"},
            "initialTurnsPage": {"data": [], "nextCursor": None},
        }
        service.sessions.remember_thread("local", result["thread"])

        async def rpc(method, params, *, on_response):
            if method == "thread/read":
                summary = {"thread": dict(result["thread"])}
                on_response(summary)
                return summary
            service._enqueue(
                "notification",
                "local",
                source,
                ("item/agentMessage/delta", {"threadId": "thread", "delta": "before"}),
            )
            on_response(result)
            service._enqueue(
                "notification",
                "local",
                source,
                ("item/agentMessage/delta", {"threadId": "thread", "delta": "after"}),
            )
            return result

        source = SimpleNamespace(rpc=rpc, close=AsyncMock())
        service.runtime.connections["local"] = source
        snapshot = await service._rpc_connection(
            "local", source, "thread/resume", {"threadId": "thread"}, snapshot=True
        )
        await self.consumed(source)
        deltas = [
            event
            for event in service.events.history
            if event["method"] == "item/agentMessage/delta"
        ]
        self.assertEqual(snapshot["eventCursor"]["id"], deltas[0]["id"])
        self.assertGreater(deltas[1]["id"], snapshot["eventCursor"]["id"])

    async def test_initial_attach_restores_prefill_model_from_warm_runtime(self):
        service = self.service
        service.sessions.remember_prefill_model(("local", "thread"), "prefilled-model")
        current = "selected-model"
        calls = []

        async def rpc(method, params, *, on_response):
            nonlocal current
            calls.append(method)
            if method == "thread/settings/update":
                current = params["model"]
                result = {}
            else:
                result = {
                    "model": current,
                    "thread": {
                        "id": "thread",
                        "cwd": "/project",
                        "model": current,
                        "status": {"type": "idle"},
                    },
                }
            on_response(result)
            return result

        source = SimpleNamespace(rpc=rpc, close=AsyncMock())
        service.runtime.connections["local"] = source
        result = await service._rpc_connection(
            "local", source, "thread/resume", {"threadId": "thread"}
        )
        self.assertEqual(result["model"], "prefilled-model")
        self.assertEqual(calls, ["thread/read", "thread/settings/update", "thread/resume"])
        current = "selected-model"
        result = await service._rpc_connection(
            "local", source, "thread/resume", {"threadId": "thread"}
        )
        self.assertEqual(result["model"], "selected-model")
        self.assertEqual(service.sessions.last_models[("local", "thread")], "prefilled-model")

    async def test_cold_resume_refreshes_cached_runtime_status_before_restoring_model(self):
        service = self.service
        key = ("local", "thread")
        service.sessions.remember_prefill_model(key, "prefilled-model")
        service.sessions.remember_thread(
            "local",
            {"id": "thread", "model": "selected-model", "status": {"type": "idle"}},
        )
        calls = []

        async def rpc(method, params, *, on_response):
            calls.append(method)
            if method == "thread/settings/update":
                raise NexusError("thread not found: thread", code=-32600)
            loaded = method == "thread/resume"
            result = {
                "model": params.get("model", "selected-model"),
                "thread": {
                    "id": "thread",
                    "model": params.get("model", "selected-model"),
                    "status": {"type": "idle" if loaded else "notLoaded"},
                },
            }
            on_response(result)
            return result

        source = SimpleNamespace(rpc=rpc, close=AsyncMock())
        service.runtime.connections["local"] = source
        result = await service._rpc_connection(
            "local", source, "thread/resume", {"threadId": "thread"}
        )
        self.assertEqual(result["model"], "prefilled-model")
        self.assertEqual(calls, ["thread/read", "thread/resume"])
        self.assertIn(key, service.sessions.observed_threads)

    async def test_old_epoch_triggers_resync_even_when_sequence_overlaps(self):
        await self.service.events.publish("local", "first", {})
        await self.service.events.publish("local", "second", {})
        iterator = self.service.events.subscribe(after=1, epoch="previous-process")
        event = await anext(iterator)
        await iterator.aclose()
        self.assertEqual(event["method"], "nexus/resync")
        self.assertEqual(event["epoch"], self.service.events.epoch)

    async def test_snapshot_reloads_range_beyond_native_page_limit(self):
        initial = {
            "thread": {},
            "data": [{"id": str(i)} for i in range(100)],
            "nextCursor": "older",
            "eventCursor": {"epoch": "instance", "id": 42},
        }
        older = {"data": [{"id": str(i)} for i in range(100, 150)], "nextCursor": "remaining"}
        with (
            patch.object(
                self.service, "thread_state", new_callable=AsyncMock, return_value={"thread": {}}
            ),
            patch.object(
                self.service, "_rpc_connection", new_callable=AsyncMock, return_value=initial
            ),
            patch.object(self.service.runtime, "connection", return_value=object()),
            patch.object(
                self.service, "history", new_callable=AsyncMock, return_value=older
            ) as history,
        ):
            result = await self.service.snapshot("local", "thread", 150)
        history.assert_awaited_once_with("local", "thread", "older", 50)
        self.assertEqual(len(result["data"]), 150)
        self.assertEqual(result["eventCursor"]["id"], 42)
        self.assertEqual(result["nextCursor"], "remaining")

    async def test_item_paginated_snapshot_and_history_and_lazy_side_context(self):
        service = self.service
        key = ("local", "side-1")
        service.sessions.remember_thread("local", {"id": "side-1", "cwd": "/project"})
        service.sessions.observed_threads.add(key)
        service.sessions.thread_settings[key] = {"summary": "auto"}
        service.sessions.goals[key] = None
        await service.sides.record(
            "local",
            {"thread": {"id": "side-1", "cwd": "/project"}},
            "parent-1",
            None,
            [
                {
                    "id": "p-turn",
                    "items": [
                        {"id": "p1", "type": "userMessage"},
                        {"id": "p2", "type": "agentMessage"},
                        {"id": "p3", "type": "commandExecution"},
                    ],
                }
            ],
            1,
        )
        self.assertNotIn("shared_context", service.sides.saved[key])

        async def rpc(method, params, *, on_response):
            if method == "thread/turns/list":
                res = {"data": [{"id": "t2", "status": "completed"}], "nextCursor": None}
            elif method == "thread/items/list":
                if not params.get("cursor"):
                    res = {
                        "data": [
                            {"turnId": "t2", "item": {"id": "i3", "type": "agentMessage"}},
                            {"turnId": "t2", "item": {"id": "i2", "type": "commandExecution"}},
                        ],
                        "nextCursor": "raw-cur-1",
                    }
                else:
                    res = {
                        "data": [{"turnId": "t2", "item": {"id": "i1", "type": "userMessage"}}],
                        "nextCursor": None,
                    }
            else:
                res = {}
            on_response(res)
            return res

        service.runtime.connections["local"] = SimpleNamespace(rpc=rpc, close=AsyncMock())
        service.runtime.status["local"] = {"status": "connected"}
        snap = await service.snapshot("local", "side-1", item_limit=2, include_shared_context=False)
        self.assertEqual(snap["nextCursor"], "items:raw-cur-1")
        self.assertTrue(snap["data"][0]["partial"])
        self.assertEqual([i["id"] for i in snap["data"][0]["items"]], ["i2", "i3"])
        self.assertTrue(snap["thread"]["sideConversation"]["hasSharedContext"])
        self.assertNotIn("sharedContext", snap["thread"]["sideConversation"])

        older = await service.history("local", "side-1", cursor=snap["nextCursor"], item_limit=2)
        self.assertIsNone(older["nextCursor"])
        self.assertEqual([i["id"] for i in older["data"][0]["items"]], ["i1"])

        page1 = await service.sides.shared_context("local", "side-1", limit=2)
        self.assertTrue(page1["hasMore"])
        self.assertEqual(page1["nextBefore"], 1)
        self.assertEqual([i["id"] for i in page1["data"][0]["items"]], ["p2", "p3"])
        page2 = await service.sides.shared_context(
            "local", "side-1", limit=2, before=page1["nextBefore"]
        )
        self.assertFalse(page2["hasMore"])
        self.assertEqual([i["id"] for i in page2["data"][0]["items"]], ["p1"])

    async def test_event_broker_filters_view_only_events_to_active_views(self):
        from nexus.events import EventBroker

        broker = EventBroker()
        received = []

        async def collect():
            async for event in broker.subscribe(views={("local", "viewed")}):
                received.append((event["method"], event["params"].get("threadId")))
                if len(received) == 3:
                    break

        task = asyncio.create_task(collect())
        await asyncio.sleep(0)
        await broker.publish(
            "local", "item/agentMessage/delta", {"threadId": "other", "delta": "x"}
        )
        await broker.publish(
            "local", "item/agentMessage/delta", {"threadId": "viewed", "delta": "y"}
        )
        await broker.publish(
            "local", "thread/status/changed", {"threadId": "other", "status": {"type": "active"}}
        )
        await broker.publish("local", "nexus/machine/updated", {"machine": {"id": "local"}})
        await asyncio.wait_for(task, timeout=2)
        self.assertEqual(
            received,
            [
                ("item/agentMessage/delta", "viewed"),
                ("thread/status/changed", "other"),
                ("nexus/machine/updated", None),
            ],
        )

    async def test_buffered_agent_messages_record_step_level_turn_tps(self):
        service = self.service
        tid = "t-tps"
        turn_id = "turn-tps"
        service.sessions.thread_settings[("local", tid)] = {"summary": "none"}

        # Step 1: user message completes at t=10.0, buffered agentMessage arrives in 20ms,
        # then tokenUsage reports 240 output tokens at t=14.0 (4000ms => 60 TPS).
        await service._notification(
            "local",
            "turn/started",
            {"threadId": tid, "turn": {"id": turn_id, "status": "inProgress"}},
            9.5,
        )
        await service._notification(
            "local",
            "item/completed",
            {"threadId": tid, "turnId": turn_id, "item": {"id": "u1", "type": "userMessage"}},
            10.0,
        )
        await service._notification(
            "local",
            "item/started",
            {"threadId": tid, "turnId": turn_id, "item": {"id": "m1", "type": "agentMessage"}},
            13.97,
        )
        await service._notification(
            "local",
            "item/agentMessage/delta",
            {"threadId": tid, "turnId": turn_id, "itemId": "m1", "delta": "hello"},
            13.975,
        )
        await service._notification(
            "local",
            "item/agentMessage/delta",
            {"threadId": tid, "turnId": turn_id, "itemId": "m1", "delta": " world"},
            13.99,
        )
        await service._notification(
            "local",
            "item/completed",
            {
                "threadId": tid,
                "turnId": turn_id,
                "item": {"id": "m1", "type": "agentMessage", "text": "hello world"},
                "contentTokenCount": 240,
            },
            13.995,
        )
        await service._notification(
            "local",
            "thread/tokenUsage/updated",
            {
                "threadId": tid,
                "turnId": turn_id,
                "tokenUsage": {"last": {"outputTokens": 240}},
            },
            14.0,
        )

        # Tool runs from 14.0 to 17.0 (must NOT be counted toward model generation time).
        await service._notification(
            "local",
            "item/started",
            {"threadId": tid, "turnId": turn_id, "item": {"id": "c1", "type": "commandExecution"}},
            14.05,
        )
        await service._notification(
            "local",
            "item/completed",
            {"threadId": tid, "turnId": turn_id, "item": {"id": "c1", "type": "commandExecution"}},
            17.0,
        )

        # Step 2: proxy captured exact response.created -> response.completed (360 tokens / 6000ms).
        service.sessions.record_response_created("local", tid, at=17.5)
        service.sessions.record_response_completed("local", tid, 360, at=23.5)
        await service._notification(
            "local",
            "thread/tokenUsage/updated",
            {
                "threadId": tid,
                "turnId": turn_id,
                "tokenUsage": {"last": {"outputTokens": 360}},
            },
            23.51,
        )
        await service._notification(
            "local",
            "turn/completed",
            {"threadId": tid, "turn": {"id": turn_id, "status": "completed", "items": []}},
            23.52,
        )

        # Cumulative turn TPS: (240 + 360) tokens / (4000 + 6000) ms = 600 / 10000ms.
        turns = [{"id": turn_id, "items": [{"id": "m1", "type": "agentMessage"}]}]
        service.records.annotate("local", tid, turns)
        self.assertIsNone(turns[0]["items"][0]["nexusTps"])
        self.assertEqual(turns[0]["nexusTps"], {"tokens": 600, "durationMs": 10000})
        completed_event = next(
            ev for ev in reversed(service.events.history) if ev["method"] == "turn/completed"
        )
        self.assertEqual(
            completed_event["params"]["turn"]["nexusTps"],
            {"tokens": 600, "durationMs": 10000},
        )
