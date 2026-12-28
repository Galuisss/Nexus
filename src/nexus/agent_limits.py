"""Per-tree scheduling, interruption, handoff, and native runtime replacement."""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from collections import OrderedDict, defaultdict
from copy import deepcopy

from .developer_inputs import developer_inputs
from .errors import NexusError
from .network import REVERSE_PORT

LIMIT_KEY = "agents.max_concurrent_threads_per_session"
V2_LIMIT_KEY = "features.multi_agent_v2.max_concurrent_threads_per_session"
EXPOSE_SERVICE_TIER_KEY = "features.multi_agent_v2.expose_spawn_agent_service_tier"
NATIVE_LIMIT_CEILING = 64
RESERVATION_TTL_SECONDS = 5.0
SPAWN_TIER_TTL_SECONDS = 60.0
DEFAULT_SUBAGENT_SERVICE_TIER = "default"
SUBAGENT_FIELDS = {"model", "reasoningEffort", "serviceTier"}
HOOK_EVENTS = ("PreToolUse", "UserPromptSubmit", "PostToolUse", "SubagentStart")
DRAIN_BLOCKED_TOOLS = ("spawn_agent", "create_thread", "fork_thread", "spawn_agents_on_csv")
SPAWN_TOOLS = ("spawn_agent", "spawn_agents_on_csv")
WAKE_TOOLS = ("followup_task", "resume_agent", "send_input")
UNLOAD_GRACE_SECONDS = 10
logger = logging.getLogger(__name__)


def native_limit_for(limit: int) -> int:
    return max(limit, NATIVE_LIMIT_CEILING)


def normalize_service_tier(value: str | None) -> str:
    if value is None:
        return DEFAULT_SUBAGENT_SERVICE_TIER
    if not isinstance(value, str):
        raise NexusError("服务档位格式无效")
    cleaned = value.strip()
    if not cleaned or cleaned == "default":
        return DEFAULT_SUBAGENT_SERVICE_TIER
    if cleaned == "fast":
        return "priority"
    return cleaned


def model_service_tiers(preset: dict) -> set[str]:
    tiers = {"default", *(tier["id"] for tier in preset.get("serviceTiers", []))}
    tiers.update(normalize_service_tier(tier) for tier in preset.get("additionalSpeedTiers", []))
    return tiers


def _is_spawn_tool(tool_name: str) -> bool:
    return not tool_name.startswith("mcp__") and tool_name.endswith(SPAWN_TOOLS)


def _is_wake_tool(tool_name: str) -> bool:
    return not tool_name.startswith("mcp__") and tool_name.endswith(WAKE_TOOLS)


def subagent_spawn(thread: dict) -> dict:
    source = thread.get("source")
    if isinstance(source, dict):
        spawn = source.get("subAgent", {}).get("thread_spawn")
        if isinstance(spawn, dict):
            return spawn
    return {}


def parent_id(thread: dict) -> str | None:
    spawn = subagent_spawn(thread)
    if parent := spawn.get("parent_thread_id"):
        return parent
    if isinstance(thread.get("source"), dict) and "subAgent" in thread["source"]:
        return thread.get("parentThreadId")
    return None


def configured_limit(config: dict) -> int:
    v2 = (config.get("features") or {}).get("multi_agent_v2")
    if isinstance(v2, dict) and v2.get("max_concurrent_threads_per_session") is not None:
        return max(1, v2["max_concurrent_threads_per_session"] - 1)
    agents = config.get("agents") or {}
    return agents.get("max_concurrent_threads_per_session", agents.get("max_threads")) or 3


def _is_client_rpc_error(error: BaseException) -> bool:
    return (
        isinstance(error, NexusError)
        and error.status_code == 400
        and error.code in {None, -32600, -32602}
    )


def _is_missing_thread_error(error: BaseException) -> bool:
    if not isinstance(error, NexusError):
        return False
    if error.status_code == 404:
        return True
    if not _is_client_rpc_error(error):
        return False
    text = error.message.lower()
    return any(
        marker in text for marker in ("thread not loaded", "thread not found", "no rollout found")
    )


def _is_inactive_interrupt_error(error: BaseException) -> bool:
    if _is_missing_thread_error(error):
        return True
    return _is_client_rpc_error(error) and "no active turn" in error.message.lower()


def _is_stale_turn_error(error: BaseException) -> bool:
    if not _is_client_rpc_error(error):
        return False
    text = error.message.lower()
    return "expected active turn id" in text or "turn not found" in text


def _is_unsubscribed_thread_error(error: BaseException) -> bool:
    return _is_client_rpc_error(error) and "not subscribed to thread" in error.message.lower()


class AgentLimits:
    def __init__(self, service):
        self.service = service
        self.database = service.database
        self.tasks: dict[tuple[str, str], asyncio.Task] = {}
        self.pausing: dict[tuple[str, str], asyncio.Task] = {}
        self.flushing: set[tuple[str, str]] = set()
        self.switching: set[tuple[str, str]] = set()
        self.parents: dict[tuple[str, str], str] = {}
        self._activity_tasks: dict[tuple[str, str], asyncio.Task] = {}
        self.hook_approvals: dict[str, dict[str, dict]] = {}
        self._prepared_limits: OrderedDict[int, int] = OrderedDict()
        self._quota_locks: dict[tuple[str, str], asyncio.Lock] = defaultdict(asyncio.Lock)
        self._reservations: dict[tuple[str, str], list[float]] = {}
        self._starting_subagents: dict[tuple[str, str], dict[str, float]] = {}
        self._prev_active: dict[tuple[str, str], set[str]] = {}
        self._pending_spawn_tiers: dict[tuple[str, str], dict[str, tuple[str, float]]] = {}
        with self.database.lock, self.database.connection as db:
            db.executescript("""CREATE TABLE IF NOT EXISTS agent_trees (
                machine_id TEXT, thread_id TEXT, state TEXT NOT NULL,
                PRIMARY KEY (machine_id, thread_id)
            );
            CREATE TABLE IF NOT EXISTS agent_tree_mail (
                id INTEGER PRIMARY KEY, machine_id TEXT, thread_id TEXT, body TEXT NOT NULL
            );""")
            self.trees = {
                (row["machine_id"], row["thread_id"]): json.loads(row["state"])
                for row in db.execute("SELECT * FROM agent_trees ORDER BY rowid")
            }
        for key, state in self.trees.items():
            for tid, tier in state.pop("subagentServiceTiers", {}).items():
                state.setdefault("subagentSettings", {})[tid] = {"serviceTier": tier}
            for child in state["members"]:
                self.parents[(key[0], child)] = key[1]
            self._seed_hook_approvals(key[0], state.get("config") or {})

    @staticmethod
    def _hooks_signature(machine_id: str, config: dict) -> str | None:
        if not all(f"hooks.{event}" in config for event in HOOK_EVENTS):
            return None
        payload = {event: config[f"hooks.{event}"] for event in HOOK_EVENTS}
        return f"{machine_id}:{json.dumps(payload, sort_keys=True, ensure_ascii=False)}"

    @staticmethod
    def _trusted_hook_entries(config: dict) -> dict[str, dict]:
        hooks_state = config.get("hooks.state")
        if not isinstance(hooks_state, dict):
            return {}
        return {
            hook_key: deepcopy(entry)
            for hook_key, entry in hooks_state.items()
            if isinstance(hook_key, str)
            and hook_key.startswith("/<session-flags>/")
            and isinstance(entry, dict)
            and entry.get("enabled") is True
            and isinstance(entry.get("trusted_hash"), str)
        }

    def _seed_hook_approvals(self, machine_id: str, config: dict) -> None:
        approvals = self._trusted_hook_entries(config)
        if approvals and (signature := self._hooks_signature(machine_id, config)):
            self.hook_approvals[signature] = approvals

    def _has_trusted_hooks(self, config: dict) -> bool:
        return all(f"hooks.{event}" in config for event in HOOK_EVENTS) and bool(
            self._trusted_hook_entries(config)
        )

    @staticmethod
    def _native_limit(state: dict) -> int:
        native = state.get("nativeLimit")
        if isinstance(native, int) and native >= 1:
            return native
        configured = (state.get("config") or {}).get(LIMIT_KEY)
        if isinstance(configured, int) and configured >= 1:
            return configured
        return state["current"]

    def _hooks_active(self, state: dict) -> bool:
        if "hooksActive" in state:
            return bool(state["hooksActive"])
        return self._has_trusted_hooks(state.get("config") or {})

    def _can_apply_live(self, state: dict, target: int) -> bool:
        return self._hooks_active(state) and target <= self._native_limit(state)

    @staticmethod
    def validate(value):
        if value is not None and (type(value) is not int or value < 1):
            raise NexusError("最大子代理数须为正整数")
        return value

    @staticmethod
    def _runtime_config(config):
        mutable = {
            "model",
            "model_reasoning_effort",
            "model_reasoning_summary",
            "service_tier",
            "approval_policy",
            "sandbox_mode",
            "default_permissions",
            "cwd",
            EXPOSE_SERVICE_TIER_KEY,
        }
        return {
            key: value
            for key, value in config.items()
            if key not in mutable and not key.startswith("sandbox_workspace_write")
        }

    def _save(self, key, state):
        self.trees[key] = state
        with self.database.lock, self.database.connection as db:
            db.execute(
                """INSERT INTO agent_trees VALUES (?, ?, ?)
                ON CONFLICT(machine_id, thread_id) DO UPDATE SET state=excluded.state""",
                (*key, json.dumps(state, ensure_ascii=False)),
            )

    @staticmethod
    def _initial(limit, override, config, *, native_limit=None, hooks_active=None):
        native = native_limit if native_limit is not None else config.get(LIMIT_KEY, limit)
        state = {
            "current": limit,
            "target": limit,
            "override": override,
            "targetOverride": override,
            "nativeLimit": native,
            "phase": "normal",
            "execution": "enabled",
            "handoffComplete": False,
            "members": [],
            "config": config,
            "error": None,
            "activeSubagents": 0,
        }
        if hooks_active is not None:
            state["hooksActive"] = bool(hooks_active)
        return state

    def key(self, machine_id, thread_id):
        return machine_id, self.parents.get((machine_id, thread_id), thread_id)

    def _supports_spawn_service_tier(self, machine_id: str) -> bool:
        runtime = getattr(self.service, "runtime", None)
        version = ((getattr(runtime, "status", None) or {}).get(machine_id) or {}).get("version")
        if not isinstance(version, str):
            return False
        match = re.match(r"^(\d+)\.(\d+)\.(\d+)", version)
        return bool(match and tuple(int(part) for part in match.groups()) >= (0, 180, 0))

    def _has_proxy(self, machine_id: str, thread_id: str) -> bool:
        tool_context = getattr(self.service, "tool_context", None)
        return bool(tool_context and tool_context.has_proxy(machine_id, thread_id))

    def _prune_pending_spawn_tiers(
        self, key: tuple[str, str], now: float
    ) -> dict[str, tuple[str, float]]:
        pending = {
            path: entry
            for path, entry in self._pending_spawn_tiers.get(key, {}).items()
            if entry[1] > now
        }
        if pending:
            self._pending_spawn_tiers[key] = pending
        else:
            self._pending_spawn_tiers.pop(key, None)
        return pending

    def record_spawn_service_tier(
        self,
        key: tuple[str, str],
        caller_thread_id: str,
        tool_input: dict | None,
    ) -> None:
        if not isinstance(tool_input, dict):
            return
        raw_tier = tool_input.get("service_tier")
        if not isinstance(raw_tier, str) or not raw_tier.strip():
            return
        tier = normalize_service_tier(raw_tier)
        task_name = tool_input.get("task_name")
        if not isinstance(task_name, str) or not task_name.strip():
            return
        task_name = task_name.strip()
        caller_path = "/root"
        if caller_thread_id != key[1]:
            caller = self.service.sessions.thread_details.get((key[0], caller_thread_id))
            if caller:
                spawn = subagent_spawn(caller)
                caller_path = spawn.get("agent_path") or caller.get("agentPath") or "/root"
        expected_path = (
            task_name if task_name.startswith("/") else f"{caller_path.rstrip('/')}/{task_name}"
        )
        now = time.monotonic()
        pending = self._prune_pending_spawn_tiers(key, now)
        pending[expected_path.casefold()] = (tier, now + SPAWN_TIER_TTL_SECONDS)
        self._pending_spawn_tiers[key] = pending

    def resolve_subagent_settings(
        self,
        machine_id: str,
        thread_id: str,
        *,
        root_thread_id: str | None = None,
        agent_name: str | None = None,
        persist: bool = False,
    ) -> dict:
        key = self.key(machine_id, thread_id)
        if key[1] == thread_id:
            if root_thread_id and root_thread_id != thread_id:
                key = (machine_id, root_thread_id)
                self.parents[(machine_id, thread_id)] = root_thread_id
            elif isinstance(agent_name, str) and agent_name and agent_name != "/root":
                return {"serviceTier": DEFAULT_SUBAGENT_SERVICE_TIER}
            else:
                return {}
        state = self.trees.get(key)
        overrides = (state or {}).get("subagentSettings", {}).get(thread_id, {})
        if "serviceTier" in overrides:
            return overrides.copy()
        path = agent_name
        if not path:
            detail = self.service.sessions.thread_details.get((machine_id, thread_id))
            if detail:
                spawn = subagent_spawn(detail)
                path = spawn.get("agent_path") or detail.get("agentPath")
        pending = self._prune_pending_spawn_tiers(key, time.monotonic())
        matched = None
        if isinstance(path, str) and path.strip():
            lookup = path.strip().casefold()
            if lookup in pending:
                matched = pending.pop(lookup)[0] if persist else pending[lookup][0]
                if persist and not pending:
                    self._pending_spawn_tiers.pop(key, None)
        if matched is not None and persist and state is not None:
            state.setdefault("subagentSettings", {})[thread_id] = {
                **overrides,
                "serviceTier": matched,
            }
            if thread_id not in state["members"]:
                state["members"].append(thread_id)
            self._save(key, state)
        return {**overrides, "serviceTier": matched or DEFAULT_SUBAGENT_SERVICE_TIER}

    async def _validate_subagent_options(self, machine_id, agents, settings):
        catalog = (await self.service.rpc(machine_id, "model/list", {}))["data"]
        models = {entry["model"]: entry for entry in catalog}
        if "model" in settings and settings["model"] not in models:
            raise NexusError("找不到指定模型，请通过 list_models 查看可用模型")
        for agent in agents:
            target = {**agent, **settings} if "model" in settings else settings
            model = target.get("model", agent.get("model"))
            choices = [models[model]] if model in models else catalog
            effort = target.get("reasoningEffort")
            tier = target.get("serviceTier")
            if effort and not any(
                opt["reasoningEffort"] == effort
                for entry in choices
                for opt in entry["supportedReasoningEfforts"]
            ):
                raise NexusError("模型不支持该思考强度，请通过 list_models 查看可用选项")
            if tier and not any(tier in model_service_tiers(entry) for entry in choices):
                raise NexusError("模型不支持该服务档位，请通过 list_models 查看可用选项")

    async def update_subagent_settings(
        self, machine_id: str, thread_id: str, settings: dict, *, single: bool = False
    ) -> dict:
        if not settings or not settings.keys() <= SUBAGENT_FIELDS:
            raise NexusError("请指定模型、思考强度或服务档位")
        settings = dict(settings)
        if "serviceTier" in settings:
            tier = normalize_service_tier(settings["serviceTier"])
            if tier not in {"default", "priority", "ultrafast"}:
                raise NexusError("服务档位格式无效")
            settings["serviceTier"] = tier
        if not all(isinstance(value, str) and value.strip() for value in settings.values()):
            raise NexusError("模型和思考强度须为非空字符串")

        key, state = await self.ensure(machine_id, thread_id)
        if single:
            if thread_id == key[1]:
                raise NexusError("仅子代理支持此设置", status_code=409)
            agents = [
                {
                    **self.service.sessions.thread_settings.get((machine_id, thread_id), {}),
                    **self.resolve_subagent_settings(machine_id, thread_id),
                    "id": thread_id,
                }
            ]
        else:
            tree = await self.list_agents(machine_id, thread_id)
            agents = [agent for agent in tree["data"] if agent["running"] and not agent["isRoot"]]
        ids = [agent["id"] for agent in agents]
        if not self.service.demo and any(not self._has_proxy(machine_id, tid) for tid in ids):
            raise NexusError("请先在主会话重载运行时，再批量修改子代理设置", status_code=409)
        if ids and (not single or settings.keys() != {"serviceTier"}):
            await self._validate_subagent_options(machine_id, agents, settings)
        if state["phase"] == "switching":
            raise NexusError("子代理上限正在切换，请完成后再修改", status_code=409)
        if ids:
            overrides = state.setdefault("subagentSettings", {})
            for tid in ids:
                overrides[tid] = {**overrides.get(tid, {}), **settings}
            if single and thread_id not in state["members"]:
                state["members"].append(thread_id)
            await self.database.run(self._save, key, state)
            for tid in ids:
                await self._emit_settings(machine_id, tid)
        return {
            "machineId": machine_id,
            "rootThreadId": key[1],
            "updated": len(ids),
            "threadIds": ids,
            "settings": settings,
        }

    def register_subagent(self, machine_id: str, thread: dict) -> None:
        tid = thread.get("id")
        ancestor = parent_id(thread)
        if not tid or not ancestor:
            return
        root = self.parents.get((machine_id, ancestor), ancestor)
        self.parents[(machine_id, tid)] = root

    def settings(self, machine_id: str, thread_id: str) -> dict:
        key = self.key(machine_id, thread_id)
        state = self.trees.get(key)
        if not state:
            return {"maxSubagents": None, "agentLimitPending": False}
        result = {
            **(deepcopy(state.get("settings", {})) if state["phase"] == "switching" else {}),
            "maxSubagents": state["targetOverride"],
            "effectiveMaxSubagents": state["current"],
            "activeSubagents": state.get("activeSubagents", 0),
            "agentLimitPending": (
                state["current"] != state["target"]
                or state["phase"] != "normal"
                or bool(state.get("reloadPending"))
            ),
            "agentControl": {
                "rootThreadId": key[1],
                "reloadPending": bool(state.get("reloadPending")),
                **{
                    name: deepcopy(state[name])
                    for name in (
                        "phase",
                        "execution",
                        "current",
                        "target",
                        "handoffComplete",
                        "error",
                    )
                },
            },
        }
        if thread_id != key[1] and (
            self._has_proxy(machine_id, thread_id) or thread_id in state.get("subagentSettings", {})
        ):
            result.update(self.resolve_subagent_settings(machine_id, thread_id))
        return result

    async def _emit_settings(self, machine_id, thread_id):
        await self.service.events.publish(
            machine_id,
            "nexus/thread/settings/updated",
            {"threadId": thread_id, "threadSettings": self.settings(machine_id, thread_id)},
        )

    async def _emit(self, key):
        for thread_id in [key[1], *self.trees[key]["members"]]:
            await self._emit_settings(key[0], thread_id)

    async def _rpc(self, machine_id, method, params, connection=None):
        if connection:
            return await self.service._rpc_connection(machine_id, connection, method, params)
        return await self.service.rpc(machine_id, method, params)

    async def root_key(self, machine_id, thread_id):
        key = self.key(machine_id, thread_id)
        if key in self.trees or key[1] != thread_id:
            return key
        thread = (await self.service.rpc(machine_id, "thread/read", {"threadId": thread_id}))[
            "thread"
        ]
        if ancestor := parent_id(thread):
            key = await self.root_key(machine_id, ancestor)
            self.parents[(machine_id, thread_id)] = key[1]
            if key in self.trees and thread_id not in self.trees[key]["members"]:
                self.trees[key]["members"].append(thread_id)
                await self.database.run(self._save, key, self.trees[key])
        return key

    def _managed_config(self, machine_id, base, overrides, limit):
        config = dict(overrides)
        native_limit = native_limit_for(limit)
        config[LIMIT_KEY] = native_limit
        config[V2_LIMIT_KEY] = native_limit + 1
        feature = (base.get("features") or {}).get("multi_agent_v2", False)
        if isinstance(feature, bool):
            config.setdefault("features.multi_agent_v2.enabled", feature)
        config.pop(EXPOSE_SERVICE_TIER_KEY, None)
        config["thread_unload_delay_secs"] = 0
        machine = self.service.machine(machine_id)
        url = (
            f"http://127.0.0.1:{REVERSE_PORT}"
            if machine.get("transport") == "ssh"
            else self.service.nexus_url
        )
        config["mcp_servers.nexus.url"] = f"{url}/mcp"
        config["mcp_servers.nexus.enabled"] = True
        for event in HOOK_EVENTS:
            field = f"hooks.{event}"
            groups = deepcopy(config.get(field, (base.get("hooks") or {}).get(event, [])))
            groups = [
                group
                for group in groups
                if not any(
                    hook.get("server") == "nexus" and hook.get("tool") == "agent_control_hook"
                    for hook in group.get("hooks", [])
                )
            ]
            inputs = {"machine_id": machine_id, "thread_id": "${session_id}", "event": event}
            if event in {"PreToolUse", "PostToolUse"}:
                inputs.update(tool_name="${tool_name}", tool_input="${tool_input}")
            groups.append(
                {
                    "hooks": [
                        {
                            "type": "mcp_tool",
                            "server": "nexus",
                            "tool": "agent_control_hook",
                            "input": inputs,
                            "timeout": 15,
                        }
                    ]
                }
            )
            if event == "PostToolUse":
                groups[-1]["matcher"] = (
                    ".*(spawn_agent|followup_task|send_message|resume_agent|spawn_agents_on_csv)$"
                )
            config[field] = groups
        if (signature := self._hooks_signature(machine_id, config)) and (
            cached := self.hook_approvals.get(signature)
        ):
            config["hooks.state"] = {
                **deepcopy((base.get("hooks") or {}).get("state") or {}),
                **deepcopy(config.get("hooks.state") or {}),
                **deepcopy(cached),
            }
        return config

    async def prepare_request(
        self, machine_id: str, method: str, params: dict, connection=None
    ) -> tuple[dict, int | None]:
        if method in {"turn/start", "turn/steer"}:
            state = self.trees.get(self.key(machine_id, params["threadId"]))
            if state and (state["execution"] != "enabled" or state["phase"] == "switching"):
                raise NexusError("代理树已暂停或正在切换子代理上限", status_code=409)
        if method not in {"thread/start", "thread/resume", "thread/fork"}:
            return params, None
        if params.get("ephemeral"):
            return params, None
        params = dict(params)
        config = dict(params.get("config") or {})
        config["features.defer_mailbox_preemption"] = True
        params["config"] = config
        if method == "thread/resume":
            key = self.key(machine_id, params["threadId"])
            state = self.trees.get(key)
            if not state or key[1] != params["threadId"]:
                return params, None
            params["config"] = {**self._runtime_config(state["config"]), **config}
            return params, None
        base = (
            await self._rpc(
                machine_id,
                "config/read",
                {"cwd": params["cwd"]} if params.get("cwd") else {},
                connection,
            )
        )["config"]
        value = self.validate(params.pop("maxSubagents", None))
        if value is None:
            value = config.get(LIMIT_KEY)
        if value is None and method == "thread/fork":
            source = self.trees.get(self.key(machine_id, params["threadId"]))
            value = source["current"] if source else None
        limit = value or configured_limit(base)
        params["config"] = self._managed_config(machine_id, base, config, limit)
        return params, limit

    async def prepare(self, machine_id: str, method: str, params: dict, connection=None) -> dict:
        prepared, limit = await self.prepare_request(machine_id, method, params, connection)
        if limit is not None:
            self._prepared_limits[id(prepared)] = limit
            if len(self._prepared_limits) > 256:
                self._prepared_limits.popitem(last=False)
        return prepared

    async def remember_created(self, machine_id, method, params, result, *, limit=None):
        if method in {"thread/start", "thread/fork"} and not params.get("ephemeral"):
            await self.database.run(self.remember_result, machine_id, method, params, result, limit)

    def remember_result(
        self, machine_id: str, method: str, params: dict, result: dict, limit: int | None = None
    ) -> None:
        if method in {"thread/start", "thread/fork"} and not params.get("ephemeral"):
            config = params.get("config") or {}
            prepared_limit = self._prepared_limits.pop(id(params), None)
            logical_limit = (
                limit
                if limit is not None
                else (prepared_limit if prepared_limit is not None else config.get(LIMIT_KEY))
            )
            if logical_limit is not None:
                key = (machine_id, result["thread"]["id"])
                inherited = self.trees.get(self.key(machine_id, params.get("threadId")))
                override = (
                    inherited["override"]
                    if inherited and method == "thread/fork"
                    else logical_limit
                )
                native_limit = config.get(LIMIT_KEY, logical_limit)
                hooks_active = self.service.demo or self._has_trusted_hooks(config)
                self._save(
                    key,
                    self._initial(
                        logical_limit,
                        override,
                        self._runtime_config(config),
                        native_limit=native_limit,
                        hooks_active=hooks_active,
                    ),
                )

    def creation_override(self, machine_id, thread_id, value):
        key = (machine_id, thread_id)
        state = self.trees.get(key)
        if state:
            state["override"] = state["targetOverride"] = value
            self._save(key, state)

    async def activate_hooks(self, machine_id, thread_id):
        if self.service.demo:
            return
        key = (machine_id, thread_id)
        state = self.trees.get(key)
        if not state:
            return
        async with self.service.turn_locks[key]:
            config = deepcopy(state["config"])
            changed, found = await self._approve_hooks(key, config)
            if changed:
                state["config"] = config
                await self.database.run(self._save, key, state)
                try:
                    await self._switch(key, await self.loaded_tree(key))
                except Exception as error:
                    await self._switch_failed(key, error)
                    raise
            elif found and not state.get("hooksActive"):
                state["hooksActive"] = True
                await self.database.run(self._save, key, state)

    async def _approve_hooks(self, key, config) -> tuple[bool, bool]:
        result = await self.service.rpc(key[0], "hooks/list", {"threadId": key[1]})
        approvals = dict(config.get("hooks.state", {}))
        nexus_approvals = {}
        changed = False
        for group in result["data"]:
            for hook in group["hooks"]:
                if (
                    hook.get("source") == "sessionFlags"
                    and hook.get("server") == "nexus"
                    and hook.get("tool") == "agent_control_hook"
                ):
                    entry = {"enabled": True, "trusted_hash": hook["currentHash"]}
                    approvals[hook["key"]] = entry
                    nexus_approvals[hook["key"]] = deepcopy(entry)
                    changed = changed or hook["trustStatus"] != "trusted" or not hook["enabled"]
        if nexus_approvals and (signature := self._hooks_signature(key[0], config)):
            self.hook_approvals[signature] = nexus_approvals
        if changed:
            config["hooks.state"] = approvals
        return changed, bool(nexus_approvals)

    async def ensure(self, machine_id, thread_id):
        key = await self.root_key(machine_id, thread_id)
        if key not in self.trees:
            thread = (await self.service.read_thread(*key, include_shared_context=False))["thread"]
            base = (await self.service.rpc(machine_id, "config/read", {"cwd": thread["cwd"]}))[
                "config"
            ]
            limit = configured_limit(base)
            if not self.service.demo:
                saved = await developer_inputs(self.service, *key)
                slots = [
                    int(match)
                    for message in saved["runtimeMessages"]
                    for match in re.findall(
                        r"There are (\d+) available concurrency slots", message["text"]
                    )
                ]
                if slots:
                    limit = slots[-1] - 1
            await self.database.run(
                self._save,
                key,
                self._initial(
                    limit,
                    None,
                    self._managed_config(machine_id, base, {}, limit),
                    native_limit=limit,
                    hooks_active=False,
                ),
            )
        return key, self.trees[key]

    async def _loaded_ids(self, machine_id):
        ids, cursor = [], None
        while True:
            params = {"cursor": cursor} if cursor else {}
            page = await self.service.rpc(machine_id, "thread/loaded/list", params)
            ids.extend(page.get("data") or ())
            cursor = page.get("nextCursor")
            if not cursor:
                break
        return ids

    async def loaded_tree(self, key):
        ids = await self._loaded_ids(key[0])
        if not ids:
            return {}
        reads = await asyncio.gather(
            *(
                self.service.rpc(key[0], "thread/read", {"threadId": thread_id})
                for thread_id in ids
            ),
            return_exceptions=True,
        )
        by_id: dict[str, dict] = {}
        for result in reads:
            if isinstance(result, BaseException):
                if _is_missing_thread_error(result):
                    continue
                raise result
            if isinstance(result, dict) and (thread := result.get("thread")):
                by_id[thread["id"]] = thread
        # A parent may unload while another client still observes its descendants.
        state = self.trees[key]
        known = {key[1], *state["members"]}
        members = known.copy()
        while (
            children := {tid for tid, thread in by_id.items() if parent_id(thread) in members}
            - members
        ):
            members.update(children)
        added = members - known
        if added:
            state["members"].extend(sorted(added))
            await self.database.run(self._save, key, state)
        for child in state["members"]:
            self.parents[(key[0], child)] = key[1]
        return {tid: by_id[tid] for tid in members if tid in by_id}

    async def _remember_member(self, machine_id: str, root_id: str, child_id: str) -> None:
        if not child_id or child_id == root_id:
            return
        self.parents[(machine_id, child_id)] = root_id
        key = (machine_id, root_id)
        if key in self.trees and child_id not in self.trees[key]["members"]:
            self.trees[key]["members"].append(child_id)
            await self.database.run(self._save, key, self.trees[key])

    async def list_agents(self, machine_id: str, thread_id: str) -> dict:
        key = await self.root_key(machine_id, thread_id)
        root_id = key[1]
        loaded_ids = await self._loaded_ids(machine_id)
        loaded_set = set(loaded_ids)
        loaded_reads = await asyncio.gather(
            *(self.service.rpc(machine_id, "thread/read", {"threadId": tid}) for tid in loaded_ids),
            return_exceptions=True,
        )
        by_id: dict[str, dict] = {}
        for result in loaded_reads:
            if isinstance(result, dict) and (thread := result.get("thread")):
                by_id[thread["id"]] = thread
                self.service.sessions.remember_thread(machine_id, deepcopy(thread))

        state = self.trees.get(key)
        members = {root_id, thread_id}
        if state:
            members.update(state["members"])
        for (mid, cid), root in list(self.parents.items()):
            if mid == machine_id and root == root_id:
                members.add(cid)

        cached_details = {
            cid: detail
            for (mid, cid), detail in self.service.sessions.thread_details.items()
            if mid == machine_id
        }
        all_known = {**cached_details, **by_id}
        while (
            children := {tid for tid, thread in all_known.items() if parent_id(thread) in members}
            - members
        ):
            members.update(children)

        # Read fresh metadata for root, current thread, and any uncached unloaded members.
        to_read = [
            tid
            for tid in members
            if tid not in by_id and (tid in {root_id, thread_id} or tid not in cached_details)
        ]
        if to_read:
            extra_reads = await asyncio.gather(
                *(
                    self.service.rpc(machine_id, "thread/read", {"threadId": tid})
                    for tid in to_read
                ),
                return_exceptions=True,
            )
            for tid, result in zip(to_read, extra_reads):
                if isinstance(result, dict) and (thread := result.get("thread")):
                    by_id[thread["id"]] = thread
                    self.service.sessions.remember_thread(machine_id, deepcopy(thread))
                elif isinstance(result, Exception) and tid == root_id and tid not in cached_details:
                    raise result

        for tid in members:
            if tid not in by_id and tid in cached_details:
                by_id[tid] = deepcopy(cached_details[tid])

        # Capture any ancestor links revealed by newly read members.
        extra_parents = {
            parent
            for tid in list(members)
            if (parent := parent_id(by_id.get(tid, {}))) and parent not in members
        }
        while extra_parents:
            members.update(extra_parents)
            parent_reads = await asyncio.gather(
                *(
                    self.service.rpc(machine_id, "thread/read", {"threadId": tid})
                    for tid in extra_parents
                    if tid not in by_id
                ),
                return_exceptions=True,
            )
            for result in parent_reads:
                if isinstance(result, dict) and (thread := result.get("thread")):
                    by_id[thread["id"]] = thread
                    self.service.sessions.remember_thread(machine_id, deepcopy(thread))
            extra_parents = {
                parent
                for tid in list(extra_parents)
                if (parent := parent_id(by_id.get(tid, {}))) and parent not in members
            }

        if state:
            added = sorted((members - {root_id}) - set(state["members"]))
            if added:
                state["members"].extend(added)
                await self.database.run(self._save, key, state)
        for child in members - {root_id}:
            self.parents[(machine_id, child)] = root_id

        entries = []
        active_subagents = 0
        for tid in members:
            thread = by_id.get(tid)
            if not thread:
                continue
            is_root = tid == root_id
            spawn = subagent_spawn(thread)
            status = deepcopy(thread.get("status") or {"type": "notLoaded"})
            if (
                not self.service.demo
                and tid not in loaded_set
                and status.get("type") != "notLoaded"
            ):
                status = {"type": "notLoaded"}
            running = (
                status.get("type") == "active"
                or (machine_id, tid) in self.service.sessions.active_turns
            )
            if running and status.get("type") != "active":
                status = {"type": "active", "activeFlags": []}
            if running and not is_root:
                active_subagents += 1
            nickname = thread.get("agentNickname") or spawn.get("agent_nickname")
            role = thread.get("agentRole") or spawn.get("agent_role")
            agent_path = (
                "/root"
                if is_root
                else (
                    spawn.get("agent_path")
                    or thread.get("agentPath")
                    or (f"/root/{nickname}" if nickname else None)
                    or thread.get("name")
                    or tid[-6:].lower()
                )
            )
            depth = (
                0 if is_root else (spawn.get("depth") if isinstance(spawn.get("depth"), int) else 1)
            )
            recency = max(
                thread.get("recencyAt") or 0,
                thread.get("updatedAt") or 0,
                thread.get("createdAt") or 0,
                thread.get("lastCompletedAt") or 0,
            )
            cached_settings = self.service.sessions.thread_settings.get((machine_id, tid)) or {}
            if not is_root and (
                self._has_proxy(machine_id, tid)
                or (state and tid in state.get("subagentSettings", {}))
            ):
                cached_settings = {
                    **cached_settings,
                    **self.resolve_subagent_settings(machine_id, tid, agent_name=agent_path),
                }
            entries.append(
                {
                    "id": tid,
                    "isRoot": is_root,
                    "parentThreadId": None if is_root else parent_id(thread),
                    "depth": depth,
                    "agentPath": agent_path,
                    "name": thread.get("name"),
                    "agentNickname": nickname,
                    "agentRole": role,
                    "model": cached_settings.get("model") or thread.get("model"),
                    "reasoningEffort": cached_settings.get("reasoningEffort")
                    or thread.get("reasoningEffort"),
                    "serviceTier": cached_settings.get("serviceTier") or thread.get("serviceTier"),
                    "status": status,
                    "running": running,
                    "createdAt": thread.get("createdAt") or 0,
                    "updatedAt": thread.get("updatedAt") or 0,
                    "recencyAt": recency,
                    "archived": bool(thread.get("archived")),
                }
            )

        if state and state.get("activeSubagents", 0) != active_subagents:
            state["activeSubagents"] = active_subagents
            await self.database.run(self._save, key, state)
            await self._emit(key)

        running_entries = sorted(
            (item for item in entries if item["running"]),
            key=lambda item: (
                not item["isRoot"],
                item["depth"],
                item["agentPath"].casefold(),
                item["createdAt"],
                item["id"],
            ),
        )
        other_entries = sorted(
            (item for item in entries if not item["running"]),
            key=lambda item: (
                not item["isRoot"],
                -item["recencyAt"],
                item["agentPath"].casefold(),
                item["id"],
            ),
        )
        return {
            "machineId": machine_id,
            "rootThreadId": root_id,
            "currentThreadId": thread_id,
            "data": [*running_entries, *other_entries],
        }

    @staticmethod
    def _idle(threads):
        return all(
            thread.get("status", {}).get("type") in {"idle", "notLoaded"}
            for thread in threads.values()
        )

    async def set_limit(self, machine_id, thread_id, value):
        self.validate(value)
        key, state = await self.ensure(machine_id, thread_id)
        if key[1] != thread_id:
            raise NexusError("请在主代理会话设置子代理上限", status_code=409)
        if state["phase"] == "switching":
            raise NexusError("子代理上限正在切换，请完成后再修改", status_code=409)
        async with self.service.turn_locks[key]:
            if value is None:
                thread = (await self.service.read_thread(*key, include_shared_context=False))[
                    "thread"
                ]
                base = (await self.service.rpc(machine_id, "config/read", {"cwd": thread["cwd"]}))[
                    "config"
                ]
                target = configured_limit(base)
            else:
                target = value
            if state["phase"] == "switching":
                raise NexusError("子代理上限正在切换，请完成后再修改", status_code=409)
            threads = await self.loaded_tree(key)
            can_live = self._can_apply_live(state, target)
            apply_now = (
                target == state["current"]
                or (target > state["current"] and can_live)
                or (target < state["current"] and can_live and not state["members"])
            )
            if apply_now:
                state.update(
                    current=target,
                    override=value,
                    target=target,
                    targetOverride=value,
                    phase="normal",
                    handoffComplete=False,
                    error=None,
                )
                await self.database.run(self._save, key, state)
                await self._release_goal(key, state)
            else:
                state.update(target=target, targetOverride=value, error=None)
                state["phase"] = "draining" if target < state["current"] else "normal"
                state["handoffComplete"] = not state["members"]
                await self.database.run(self._save, key, state)
                if not self.service.demo and (
                    target > state["current"]
                    or target < state["current"]
                    and state["handoffComplete"]
                ):
                    await self._hold_goal(key, state)
            await self._emit(key)
            if threads:
                await self._inject(key)
            self.schedule(key)

    def context(self, state):
        text = f"Nexus agent tree: execution={state['execution']}; phase={state['phase']}; current subagent limit={state['current']}; requested limit={state['target']}. "
        if state["phase"] == "draining":
            text += "While draining, do not create new agents. Existing agents may continue or resume within the current limit to finish work and prepare handoff documents. When handoff is complete, the root must call complete_agent_handoff with its machine and thread IDs, then finish its turn so the tree can reload. Agent identities and history are retained."
        elif state["execution"] != "enabled":
            text += "The agent tree is paused. Keep queued messages and wait for the user to resume the root."
        elif state["target"] > state["current"]:
            text += (
                f"Normal scheduling is enabled within the current limit of {state['current']} concurrent subagents "
                "(excluding /root). A requested increase becomes available after the idle-tree switch."
            )
        else:
            text += (
                f"Normal scheduling is enabled. Enforce the Nexus subagent limit of {state['current']} concurrent subagents "
                "(excluding /root), which supersedes any higher native concurrency slot count. "
                'Spawned subagents default to serviceTier="default" (non-fast) regardless of /root speed; '
                "use Nexus MCP list_agents to inspect settings, update_thread_settings for one "
                "subagent, or update_subagent_settings(model?, reasoning_effort?, service_tier?) "
                "for all running subagents."
            )
        return text

    async def _inject(self, key):
        await self.service.rpc(
            key[0],
            "thread/inject_items",
            {
                "threadId": key[1],
                "items": [
                    {
                        "type": "message",
                        "role": "developer",
                        "content": [{"type": "input_text", "text": self.context(self.trees[key])}],
                    }
                ],
            },
        )

    async def complete(self, machine_id, thread_id):
        key, state = await self.ensure(machine_id, thread_id)
        if key[1] != thread_id:
            raise NexusError("交接完成须由主代理提交", status_code=409)
        if state["phase"] != "draining":
            raise NexusError("当前没有待完成的子代理上限交接", status_code=409)
        if not self.service.demo:
            await self._hold_goal(key, state)
        state["handoffComplete"] = True
        await self.database.run(self._save, key, state)
        await self._emit(key)
        self.schedule(key)
        return self.settings(*key)

    async def reload(self, machine_id: str, thread_id: str) -> dict:
        key, state = await self.ensure(machine_id, thread_id)
        if key[1] != thread_id:
            raise NexusError("请在主代理会话重载运行时", status_code=409)
        if state["phase"] == "switching":
            raise NexusError("运行时正在重载，请稍候", status_code=409)
        async with self.service.turn_locks[key]:
            if state["phase"] == "switching":
                raise NexusError("运行时正在重载，请稍候", status_code=409)
            threads = await self.loaded_tree(key)
            state["error"] = None
            if self._idle(threads):
                state["reloadPending"] = True
                await self.database.run(self._save, key, state)
                try:
                    await self._switch(key, threads)
                except Exception as error:
                    await self._switch_failed(key, error)
                    raise
            else:
                state["reloadPending"] = True
                await self.database.run(self._save, key, state)
                if not self.service.demo:
                    await self._hold_goal(key, state)
                await self._emit(key)
                self.schedule(key)
        return self.settings(*key)

    async def _refresh_activity(self, key):
        try:
            if not self._connected(key[0]) or key not in self.trees:
                return
            await self._activity(key, await self.loaded_tree(key))
            self.schedule(key)
        except Exception:
            logger.debug("Could not refresh agent tree activity for %s/%s", *key, exc_info=True)
        finally:
            self._activity_tasks.pop(key, None)

    def _prune_quota_state(
        self, key: tuple[str, str], now: float
    ) -> tuple[list[float], dict[str, float]]:
        reservations = [exp for exp in self._reservations.get(key, ()) if exp > now]
        if reservations:
            self._reservations[key] = reservations
        else:
            self._reservations.pop(key, None)
        starting = {
            tid: exp for tid, exp in self._starting_subagents.get(key, {}).items() if exp > now
        }
        if starting:
            self._starting_subagents[key] = starting
        else:
            self._starting_subagents.pop(key, None)
        return reservations, starting

    def _note_subagent_active(self, key: tuple[str, str], child_id: str) -> None:
        if not child_id or child_id == key[1] or key not in self.trees:
            return
        now = asyncio.get_running_loop().time()
        reservations, _ = self._prune_quota_state(key, now)
        prev = self._prev_active.setdefault(key, set())
        if child_id not in prev:
            prev.add(child_id)
            if reservations:
                reservations.pop(0)
                if not reservations:
                    self._reservations.pop(key, None)

    def _note_subagent_inactive(self, key: tuple[str, str], child_id: str) -> None:
        if not child_id or child_id == key[1]:
            return
        if starting := self._starting_subagents.get(key):
            starting.pop(child_id, None)
            if not starting:
                self._starting_subagents.pop(key, None)
        if prev := self._prev_active.get(key):
            prev.discard(child_id)

    @staticmethod
    def _target_matches_active(
        key: tuple[str, str],
        caller_thread_id: str,
        tool_input: dict | None,
        threads: dict[str, dict],
        live_active: set[str],
    ) -> bool:
        if not isinstance(tool_input, dict):
            return False
        target = tool_input.get("target") or tool_input.get("id") or tool_input.get("agent_id")
        if not isinstance(target, str) or not target.strip():
            return False
        target = target.strip()
        if target in live_active:
            return True
        caller = threads.get(caller_thread_id)
        caller_path = "/root"
        if caller and caller_thread_id != key[1]:
            caller_spawn = subagent_spawn(caller)
            caller_path = caller_spawn.get("agent_path") or caller.get("agentPath") or "/root"
        candidates = {target}
        if not target.startswith("/"):
            candidates.add(f"{caller_path.rstrip('/')}/{target}")
        for tid in live_active:
            thread = threads.get(tid)
            if not thread:
                continue
            spawn = subagent_spawn(thread)
            names = {
                tid,
                spawn.get("agent_path"),
                thread.get("agentPath"),
                spawn.get("agent_nickname"),
                thread.get("agentNickname"),
            }
            if candidates.intersection(name for name in names if name):
                return True
        return False

    async def _acquire_slot(
        self,
        key: tuple[str, str],
        thread_id: str,
        event: str,
        tool_name: str,
        tool_input: dict | None,
    ) -> str | None:
        async with self._quota_locks[key]:
            state = self.trees.get(key)
            if not state:
                return None
            limit = state["current"]
            threads = await self.loaded_tree(key)
            now = asyncio.get_running_loop().time()
            reservations, starting = self._prune_quota_state(key, now)
            active_ids = {
                tid
                for tid, thread in threads.items()
                if tid != key[1] and thread.get("status", {}).get("type") == "active"
            }
            live_active = active_ids | set(starting)
            prev = self._prev_active.get(key, set())
            newly_active = len(live_active - prev)
            if newly_active and reservations:
                del reservations[:newly_active]
                if not reservations:
                    self._reservations.pop(key, None)
            self._prev_active[key] = set(live_active)

            if event == "SubagentStart":
                live_others = live_active - ({thread_id} if thread_id != key[1] else set())
                if len(live_others) >= limit:
                    return f"已达到当前最大子代理数上限（{limit}），请等待现有子代理完成后重试"
                if thread_id != key[1]:
                    already_known = thread_id in live_active
                    starting[thread_id] = now + RESERVATION_TTL_SECONDS
                    self._starting_subagents[key] = starting
                    self._prev_active[key].add(thread_id)
                    if not already_known and reservations:
                        reservations.pop(0)
                        if not reservations:
                            self._reservations.pop(key, None)
                return None

            if _is_wake_tool(tool_name) and self._target_matches_active(
                key, thread_id, tool_input, threads, live_active
            ):
                return None

            occupied = len(live_active) + len(reservations)
            if occupied >= limit:
                return f"已达到当前最大子代理数上限（{limit}），请等待现有子代理完成后重试"

            reservations.append(now + RESERVATION_TTL_SECONDS)
            self._reservations[key] = reservations
            return None

    async def hook(self, machine_id, thread_id, event, tool_name="", tool_input=None):
        key, state = await self.ensure(machine_id, thread_id)
        if event == "PostToolUse":
            if key not in self._activity_tasks or self._activity_tasks[key].done():
                self._activity_tasks[key] = asyncio.create_task(
                    self._refresh_activity(key), name=f"agent-activity-{key[1]}"
                )
            return {}
        blocked = state["execution"] != "enabled" or state["phase"] == "switching"
        reason = "代理树已暂停或正在切换子代理上限"
        if (
            not blocked
            and event == "PreToolUse"
            and state["phase"] == "draining"
            and tool_name.endswith(DRAIN_BLOCKED_TOOLS)
        ):
            blocked, reason = (
                True,
                "正在收尾交接，请使用现有代理，完成后调用 complete_agent_handoff",
            )
        if not blocked and (
            event == "SubagentStart"
            or (event == "PreToolUse" and (_is_spawn_tool(tool_name) or _is_wake_tool(tool_name)))
        ):
            if quota_reason := await self._acquire_slot(
                key, thread_id, event, tool_name, tool_input
            ):
                blocked, reason = True, quota_reason
        if blocked:
            if event in {"UserPromptSubmit", "SubagentStart"}:
                return {"continue": False, "stopReason": reason}
            return {
                "hookSpecificOutput": {
                    "hookEventName": "PreToolUse",
                    "permissionDecision": "deny",
                    "permissionDecisionReason": reason,
                }
            }
        if event == "PreToolUse" and _is_spawn_tool(tool_name):
            self.record_spawn_service_tier(key, thread_id, tool_input)
        if state["phase"] == "draining" or event == "UserPromptSubmit":
            return {
                "hookSpecificOutput": {
                    "hookEventName": event,
                    "additionalContext": self.context(state),
                }
            }
        return {}

    async def _interrupt_thread(
        self,
        machine_id: str,
        thread_id: str,
        *,
        sent: dict[tuple[str, str], float] | None = None,
    ) -> None:
        key = (machine_id, thread_id)
        try:
            active = await self.service.active_turn_id(machine_id, thread_id)
        except NexusError as error:
            if _is_missing_thread_error(error):
                self.service.sessions.active_turns.pop(key, None)
                return
            raise
        if not active:
            return
        now = asyncio.get_running_loop().time()
        if sent is not None and now - sent.get((thread_id, active), float("-inf")) < 1.0:
            return
        resumed = False
        refreshed = False
        while active:
            try:
                await self.service.rpc(
                    machine_id, "turn/interrupt", {"threadId": thread_id, "turnId": active}
                )
                if sent is not None:
                    sent[(thread_id, active)] = asyncio.get_running_loop().time()
                return
            except NexusError as error:
                if _is_inactive_interrupt_error(error):
                    self.service.sessions.active_turns.pop(key, None)
                    return
                if _is_unsubscribed_thread_error(error) and not resumed:
                    resumed = True
                    try:
                        await self.service.rpc(
                            machine_id,
                            "thread/resume",
                            {"threadId": thread_id, "excludeTurns": True},
                        )
                    except NexusError as resume_error:
                        if _is_missing_thread_error(resume_error):
                            self.service.sessions.active_turns.pop(key, None)
                            return
                        raise
                    continue
                if _is_stale_turn_error(error) and not refreshed:
                    refreshed = True
                    self.service.sessions.active_turns.pop(key, None)
                    try:
                        fresh = await self.service.active_turn_id(machine_id, thread_id)
                    except NexusError as list_error:
                        if _is_missing_thread_error(list_error):
                            return
                        raise
                    if not fresh or fresh == active:
                        return
                    active = fresh
                    continue
                raise

    def _start_pause(self, key: tuple[str, str]) -> asyncio.Task:
        existing = self.pausing.get(key)
        if existing and not existing.done():
            return existing
        task = asyncio.create_task(self._pause_tree(key), name=f"agent-pause-{key[1]}")
        self.pausing[key] = task

        def cleanup(done: asyncio.Task) -> None:
            if self.pausing.get(key) is done:
                self.pausing.pop(key, None)
            if not done.cancelled():
                exc = done.exception()
                if exc is not None:
                    logger.debug("Agent tree pause ended with error for %s/%s: %s", *key, exc)

        task.add_done_callback(cleanup)
        return task

    async def _pause_tree(self, key: tuple[str, str]) -> dict:
        state = self.trees.get(key)
        if not state:
            return {}
        previous_execution = state["execution"]
        paused_goal = False
        if state["execution"] != "stopping" or state.get("error") is not None:
            state.update(execution="stopping", error=None)
            await self.database.run(self._save, key, state)
            await self._emit(key)
        try:
            try:
                goal = (await self.service.read_goal(*key)).get("goal")
            except NexusError as error:
                if not self._connected(key[0]):
                    raise
                logger.warning("Could not read goal while pausing %s/%s: %s", *key, error)
                goal = None
            if goal and goal["status"] == "active":
                state["resumeGoal"] = True
                paused_goal = True
                await self.database.run(self._save, key, state)
                try:
                    await self.service.rpc(
                        key[0],
                        "thread/goal/set",
                        {"threadId": key[1], "status": "paused", "origin": "user"},
                    )
                except NexusError as error:
                    if not self._connected(key[0]):
                        raise
                    logger.warning("Could not pause goal while pausing %s/%s: %s", *key, error)
            sent: dict[tuple[str, str], float] = {}
            while not self.service.closing:
                if key not in self.trees:
                    return {}
                if state["phase"] == "switching":
                    break
                threads = await self.loaded_tree(key)
                running = [
                    tid
                    for tid, thread in threads.items()
                    if thread.get("status", {}).get("type") == "active"
                ]
                if not running:
                    break
                for tid in sorted(running, key=lambda tid: tid != key[1]):
                    await self._interrupt_thread(key[0], tid, sent=sent)
                await asyncio.sleep(0.05)
            if self.service.closing or key not in self.trees:
                return {}
            if state["execution"] == "stopping":
                state.update(execution="paused", error=None)
                await self.database.run(self._save, key, state)
                await self._emit(key)
            self.schedule(key)
            return {"agentControl": self.settings(*key)["agentControl"]}
        except asyncio.CancelledError:
            raise
        except Exception as error:
            logger.exception("Could not pause agent tree %s/%s", *key)
            if (
                not self.service.closing
                and self._connected(key[0])
                and key in self.trees
                and state["execution"] == "stopping"
            ):
                if paused_goal:
                    state.pop("resumeGoal", None)
                state["error"] = str(error)
                state["execution"] = "paused" if previous_execution == "paused" else "enabled"
                await self.database.run(self._save, key, state)
                await self._emit(key)
            raise

    async def pause(self, machine_id, thread_id, turn_id=None):
        key, state = await self.ensure(machine_id, thread_id)
        if thread_id != key[1]:
            threads = await self.loaded_tree(key)
            scope = {thread_id}
            while (
                children := {tid for tid, thread in threads.items() if parent_id(thread) in scope}
                - scope
            ):
                scope.update(children)
            for tid in sorted(scope, key=lambda tid: tid != thread_id):
                await self._interrupt_thread(machine_id, tid)
            return {}
        if state["phase"] == "switching":
            state["execution"] = "paused"
            await self.database.run(self._save, key, state)
            await self._emit(key)
            return {"agentControl": self.settings(*key)["agentControl"]}
        task = self._start_pause(key)
        return await asyncio.shield(task)

    async def gate_message(self, machine_id, thread_id, body):
        key = self.key(machine_id, thread_id)
        state = self.trees.get(key)
        if not state:
            return False
        human = body.get("actor", "human") == "human"
        if human and thread_id != key[1] and state["execution"] != "enabled":
            raise NexusError("请先恢复主代理", status_code=409)
        if human and thread_id == key[1] and state["execution"] != "enabled":
            if state["execution"] == "stopping":
                if not self.service.closing and self._connected(key[0]):
                    self._start_pause(key)
                raise NexusError("代理树仍在停止中", status_code=409)
            state["execution"] = "enabled"
            await self.database.run(self._save, key, state)
            await self._emit(key)
        if state["phase"] == "switching" or state["execution"] != "enabled":
            await self.database.execute(
                "INSERT INTO agent_tree_mail(machine_id,thread_id,body) VALUES (?,?,?)",
                (machine_id, thread_id, json.dumps(body)),
            )
            return True
        return False

    def suppressed(self, machine_id, thread_id):
        state = self.trees.get(self.key(machine_id, thread_id))
        return bool(state and state["phase"] == "switching")

    async def native_event(self, machine_id, method, params):
        thread_id = params.get("threadId") or params.get("thread", {}).get("id")
        if method == "thread/started" and (thread := params.get("thread")):
            if ancestor := parent_id(thread):
                root = self.parents.get((machine_id, ancestor), ancestor)
                await self._remember_member(machine_id, root, thread["id"])
                self._note_subagent_active((machine_id, root), thread["id"])
                spawn = subagent_spawn(thread)
                agent_name = spawn.get("agent_path") or thread.get("agentPath")
                await self.database.run(
                    self.resolve_subagent_settings,
                    machine_id,
                    thread["id"],
                    root_thread_id=root,
                    agent_name=agent_name,
                    persist=True,
                )
        elif method in {"item/started", "item/completed"} and (item := params.get("item")):
            item_type = item.get("type")
            if item_type == "subAgentActivity" and item.get("agentThreadId"):
                await self._remember_member(
                    machine_id, self.key(machine_id, thread_id)[1], item["agentThreadId"]
                )
            elif item_type == "collabAgentToolCall":
                root = self.key(machine_id, thread_id)[1]
                for child_id in item.get("receiverThreadIds") or ():
                    await self._remember_member(machine_id, root, child_id)
        key = self.key(machine_id, thread_id)
        if method == "thread/goal/cleared":
            await self.goal_changed(machine_id, thread_id)
        if key in self.trees and thread_id and thread_id != key[1]:
            if method == "turn/started":
                self._note_subagent_active(key, thread_id)
            elif method in {"turn/completed", "thread/closed"}:
                self._note_subagent_inactive(key, thread_id)
        if key in self.trees and method in {
            "turn/completed",
            "thread/closed",
            "thread/status/changed",
        }:
            self.schedule(key)
        if method == "turn/started" and not self.suppressed(machine_id, thread_id):
            self.flush(machine_id, thread_id)
            state = self.trees.get(key)
            if (
                state
                and key[1] == thread_id
                and state["execution"] == "enabled"
                and state.pop("resumeGoal", False)
            ):
                await self.database.run(self._save, key, state)
                task = asyncio.create_task(
                    self.service.rpc(
                        machine_id,
                        "thread/goal/set",
                        {"threadId": thread_id, "status": "active", "origin": "user"},
                    )
                )
                self.service.observer_tasks.add(task)
                task.add_done_callback(self.service.observer_tasks.discard)

    def connected(self, machine_id):
        for key, state in self.trees.items():
            if key[0] != machine_id:
                continue
            if state["execution"] == "stopping":
                self._start_pause(key)
            else:
                self.schedule(key)

    def _connected(self, machine_id):
        return self.service.demo or (
            self.service.runtime.status.get(machine_id, {}).get("status") == "connected"
        )

    def schedule(self, key):
        state = self.trees[key]
        if state["execution"] == "stopping":
            if not self.service.closing and self._connected(key[0]):
                self._start_pause(key)
            return
        ready = state["current"] != state["target"] and (
            state["phase"] != "draining" or state["handoffComplete"]
        )
        if self.service.closing or not self._connected(key[0]) or key in self.switching:
            return
        if not (
            ready
            or state["phase"] == "switching"
            or state.get("reloadPending")
            or state.get("activeSubagents")
            or state.get("restoreChild")
        ):
            return
        if key not in self.tasks or self.tasks[key].done():
            self.tasks[key] = asyncio.create_task(self._run(key), name=f"agent-limit-{key[1]}")

    async def _run(self, key):
        try:
            while not self.service.closing:
                state = self.trees.get(key)
                if not state:
                    return
                async with self.service.turn_locks[key]:
                    if state.get("restoreChild"):
                        await self._restore_child(key)
                    threads = await self.loaded_tree(key)
                    await self._activity(key, threads)
                    reload_pending = bool(state.get("reloadPending"))
                    pending = (
                        state["current"] != state["target"]
                        or state["phase"] == "switching"
                        or reload_pending
                    )
                    ready = (
                        reload_pending or state["phase"] != "draining" or state["handoffComplete"]
                    )
                    if pending and ready and self._idle(threads):
                        if (
                            not reload_pending
                            and state["phase"] != "switching"
                            and self._can_apply_live(state, state["target"])
                        ):
                            state.update(
                                current=state["target"],
                                override=state["targetOverride"],
                                phase="normal",
                                handoffComplete=False,
                                error=None,
                            )
                            await self.database.run(self._save, key, state)
                            await self._emit(key)
                            if threads:
                                await self._inject(key)
                            await self._release_goal(key, state)
                            if state["execution"] == "enabled":
                                self.flush(*key)
                            return
                        await self._switch(key, threads)
                        return
                    if (not pending or not ready) and not state.get("activeSubagents"):
                        return
                await asyncio.sleep(0.5 if pending else 2.0)
        except asyncio.CancelledError:
            raise
        except Exception as error:
            logger.exception("Could not switch agent tree %s/%s", *key)
            if key in self.trees:
                await self._switch_failed(key, error)

    async def _switch_failed(self, key, error):
        state = self.trees[key]
        state["error"] = str(error)
        # Reconnection resumes an interrupted replacement. A failed replacement on
        # a live connection must release the input gate at the previous limit.
        rollback = state["phase"] == "switching" and self._connected(key[0])
        if rollback:
            state.pop("reloadPending", None)
            state.update(
                phase="normal",
                target=state["current"],
                targetOverride=state["override"],
                handoffComplete=False,
            )
        await self.database.run(self._save, key, state)
        await self._emit(key)
        if rollback:
            self.flush(*key)
            await self._release_goal(key, state)

    async def _restore_child(self, key):
        state = self.trees[key]
        params = {"threadId": state["restoreChild"]}
        thread = (await self.service.rpc(key[0], "thread/read", params))["thread"]
        if thread.get("archived"):
            await self.service.rpc(key[0], "thread/unarchive", params)
        del state["restoreChild"]
        await self.database.run(self._save, key, state)

    async def _wait_unloaded(self, key, ids):
        if not ids:
            return
        loop = asyncio.get_running_loop()
        deadline = loop.time() + UNLOAD_GRACE_SECONDS
        while remaining := ids.intersection(await self._loaded_ids(key[0])):
            if loop.time() >= deadline:
                await self._unload_retained(key, remaining)
                return
            await asyncio.sleep(0.1)

    async def _unload_retained(self, key, remaining):
        # Codex auto-subscribes other clients to spawned agents. Unsubscribe only
        # detaches Nexus. Archive closes the idle runtime across all connections.
        if key[1] in remaining:
            raise NexusError("主会话仍被其他客户端占用，请关闭后重试")
        threads = await self.loaded_tree(key)
        if not self._idle(threads):
            raise NexusError("代理树已开始执行，请在空闲后重试")
        state = self.trees[key]
        for child in remaining:
            params = {"threadId": child}
            try:
                thread = (await self.service.rpc(key[0], "thread/read", params))["thread"]
            except NexusError as error:
                if _is_missing_thread_error(error):
                    continue
                raise
            if thread["status"]["type"] == "notLoaded":
                continue
            if thread["status"]["type"] != "idle" or thread.get("archived"):
                raise NexusError("子代理仍被占用，请稍后重试")
            state["restoreChild"] = child
            await self.database.run(self._save, key, state)
            try:
                await self.service.rpc(key[0], "thread/archive", params)
            finally:
                await self._restore_child(key)
        if remaining.intersection(await self._loaded_ids(key[0])):
            raise NexusError("子代理仍被占用，请稍后重试")

    async def _activity(self, key, threads):
        state = self.trees[key]
        count = sum(
            tid != key[1] and thread.get("status", {}).get("type") == "active"
            for tid, thread in threads.items()
        )
        if state.get("activeSubagents", 0) != count:
            state["activeSubagents"] = count
            await self.database.run(self._save, key, state)
            await self._emit(key)

    async def _switch(self, key, threads):
        self.switching.add(key)
        try:
            await self._replace_runtime(key, threads)
        finally:
            self.switching.discard(key)

    async def _replace_runtime(self, key, threads):
        state = self.trees[key]
        settings = deepcopy(
            self.service.sessions.thread_settings.get(key) or state.get("settings", {})
        )
        state["settings"] = settings
        state.update(phase="switching", error=None)
        await self.database.run(self._save, key, state)
        await self._emit(key)
        if not self.service.demo and key[1] in threads:
            await self._hold_goal(key, state)
        fresh = self.service.sessions.fresh_threads.get(key)
        empty = fresh is not None and not fresh["turns"]
        if not self.service.demo:
            if empty:
                await self._inject(key)
            children = set(threads) - {key[1]}
            for child in children:
                await self.service.rpc(key[0], "thread/unsubscribe", {"threadId": child})
            await self._wait_unloaded(key, children)
            if key[1] in threads:
                await self.service.rpc(key[0], "thread/unsubscribe", {"threadId": key[1]})
                await self._wait_unloaded(key, {key[1]})
        native_limit = native_limit_for(state["target"])
        config = {
            **self._runtime_config(state["config"]),
            LIMIT_KEY: native_limit,
            V2_LIMIT_KEY: native_limit + 1,
        }
        tool_context = getattr(self.service, "tool_context", None)
        if not self.service.demo and tool_context is not None:
            await tool_context.ensure_passthrough(key[0], key[1], config)
        await self.service.rpc(
            key[0], "thread/resume", {"threadId": key[1], "excludeTurns": True, "config": config}
        )
        hooks_active = True
        if not self.service.demo:
            changed, found = await self._approve_hooks(key, config)
            if changed:
                await self.service.rpc(key[0], "thread/unsubscribe", {"threadId": key[1]})
                await self._wait_unloaded(key, {key[1]})
                await self.service.rpc(
                    key[0],
                    "thread/resume",
                    {"threadId": key[1], "excludeTurns": True, "config": config},
                )
            hooks_active = found
        restored = {
            name: settings[name]
            for name in ("model", "serviceTier", "approvalPolicy", "collaborationMode", "summary")
            if name in settings
        }
        if "reasoningEffort" in settings:
            restored["effort"] = settings["reasoningEffort"]
        if "sandbox" in settings:
            restored["sandboxPolicy"] = settings["sandbox"]
        if restored:
            await self.service.rpc(
                key[0], "thread/settings/update", {"threadId": key[1], **restored}
            )
        state.pop("reloadPending", None)
        state.update(
            current=state["target"],
            override=state["targetOverride"],
            nativeLimit=native_limit,
            hooksActive=hooks_active,
            phase="normal",
            handoffComplete=False,
            config=config,
        )
        await self.database.run(self._save, key, state)
        if empty:
            self.service.sessions.fresh_threads[key] = {
                **deepcopy(self.service.sessions.thread_details[key]),
                "turns": [],
            }
        await self._emit(key)
        await self._release_goal(key, state)
        if state["execution"] == "enabled":
            self.flush(*key)

    async def _hold_goal(self, key, state):
        goal = (await self.service.read_goal(*key)).get("goal")
        if goal and goal["status"] == "active":
            state["switchGoal"] = True
            await self.database.run(self._save, key, state)
            await self.service.rpc(
                key[0],
                "thread/goal/set",
                {"threadId": key[1], "status": "paused", "origin": "automatic"},
            )

    async def _release_goal(self, key, state):
        if state.pop("switchGoal", False):
            if state["execution"] == "enabled":
                await self.service.rpc(
                    key[0],
                    "thread/goal/set",
                    {"threadId": key[1], "status": "active", "origin": "automatic"},
                )
            else:
                state["resumeGoal"] = True
            await self.database.run(self._save, key, state)

    async def goal_changed(self, machine_id, thread_id):
        key = self.key(machine_id, thread_id)
        if key[1] == thread_id and (state := self.trees.get(key)):
            state.pop("switchGoal", None)
            state.pop("resumeGoal", None)
            await self.database.run(self._save, key, state)

    def flush(self, machine_id, thread_id):
        key = (machine_id, thread_id)
        if key not in self.flushing and self.key(*key) in self.trees:
            self.flushing.add(key)
            task = asyncio.create_task(self._flush(key))
            self.service.observer_tasks.add(task)
            task.add_done_callback(self.service.observer_tasks.discard)

    async def _flush(self, key):
        try:
            while True:
                state = self.trees.get(self.key(*key))
                if not state or state["execution"] != "enabled" or state["phase"] == "switching":
                    return
                row = await self.database.fetchone(
                    "SELECT * FROM agent_tree_mail WHERE machine_id=? AND thread_id=? ORDER BY id LIMIT 1",
                    key,
                )
                if not row:
                    return
                await self.service.send_message(*key, json.loads(row["body"]))
                await self.database.execute("DELETE FROM agent_tree_mail WHERE id=?", (row["id"],))
        except Exception:
            logger.exception("Could not deliver queued agent messages to %s/%s", *key)
        finally:
            self.flushing.discard(key)

    async def forget(self, machine_id, thread_id):
        key = (machine_id, thread_id)
        for tasks in (self.tasks, self.pausing, self._activity_tasks):
            if task := tasks.pop(key, None):
                task.cancel()

        def erase():
            with self.database.lock, self.database.connection as db:
                db.execute("DELETE FROM agent_trees WHERE machine_id=? AND thread_id=?", key)
                db.execute("DELETE FROM agent_tree_mail WHERE machine_id=? AND thread_id=?", key)

        await self.database.run(erase)
        self.trees.pop(key, None)
        self._quota_locks.pop(key, None)
        self._reservations.pop(key, None)
        self._starting_subagents.pop(key, None)
        self._prev_active.pop(key, None)
        self._pending_spawn_tiers.pop(key, None)
        self.parents = {
            child: root
            for child, root in self.parents.items()
            if child != key and (child[0], root) != key
        }

    async def close(self):
        all_tasks = [*self.tasks.values(), *self.pausing.values(), *self._activity_tasks.values()]
        for task in all_tasks:
            task.cancel()
        await asyncio.gather(*all_tasks, return_exceptions=True)
