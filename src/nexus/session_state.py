"""Session state derived from backend responses and notifications."""

from copy import deepcopy
from io import StringIO
from time import monotonic

from .database import Database


def is_subagent(thread: dict) -> bool:
    return isinstance(thread.get("source"), dict) and "subAgent" in thread["source"]


def thread_time(thread: dict, sort_key: str = "recency_at") -> int:
    field = {"recency_at": "recencyAt", "updated_at": "updatedAt", "created_at": "createdAt"}[
        sort_key
    ]
    value = thread.get(field) or thread.get("updatedAt") or thread.get("createdAt") or 0
    return max(value, thread.get("lastCompletedAt") or 0) if sort_key == "recency_at" else value


class StreamingMessage:
    def __init__(self, params: dict, measure: bool):
        self.turn_id = params["turnId"]
        self.item = params["item"]
        self.text = StringIO()
        self.text.write(self.item.get("text", ""))
        self.measure = measure and self.text.tell() == 0
        self.timing: tuple[float, float] | None = None

    def append(self, delta: str, received_at: float) -> None:
        self.text.write(delta)
        if self.measure:
            self.timing = (self.timing[0] if self.timing else received_at, received_at)

    @property
    def duration_ms(self) -> int:
        # Completion can arrive after the model resumes hidden reasoning.
        if not self.measure or not self.timing:
            return 0
        return round((self.timing[1] - self.timing[0]) * 1000)

    def entry(self) -> dict:
        return {"turnId": self.turn_id, "item": {**self.item, "text": self.text.getvalue()}}


class SessionState:
    def __init__(self, database: Database | None = None):
        self.database = database
        self.last_models: dict[tuple[str, str], str] = {}
        if database:
            with database.lock, database.connection as db:
                db.execute("""CREATE TABLE IF NOT EXISTS thread_models (
                    machine_id TEXT, thread_id TEXT, model TEXT NOT NULL,
                    PRIMARY KEY (machine_id, thread_id)
                )""")
                self.last_models = {
                    (row["machine_id"], row["thread_id"]): row["model"]
                    for row in db.execute("SELECT * FROM thread_models")
                }
        self.active_turns: dict[tuple[str, str], str] = {}
        self.observed_threads: set[tuple[str, str]] = set()
        self.recovering_turns: dict[tuple[str, str], str] = {}
        self.retrying_turns: dict[tuple[str, str], dict] = {}
        self.upstream_errors: dict[tuple[str, str], dict] = {}
        self.thread_details: dict[tuple[str, str], dict] = {}
        self.fresh_threads: dict[tuple[str, str], dict] = {}
        self.thread_settings: dict[tuple[str, str], dict] = {}
        self.token_usage: dict[tuple[str, str], dict] = {}
        self.goals: dict[tuple[str, str], dict | None] = {}
        self.goal_support: dict[tuple[str, str], bool] = {}
        self.compaction_ids: dict[tuple[str, str], set[str]] = {}
        self.compactions_loaded: set[tuple[str, str]] = set()
        self.streaming_messages: dict[tuple[str, str], dict[str, StreamingMessage]] = {}
        self.active_step_tools: dict[tuple[str, str], set[str]] = {}
        self.step_started_at: dict[tuple[str, str], float | None] = {}
        self.agy_output_tokens: dict[tuple[str, str], int] = {}
        self.response_created_at: dict[tuple[str, str], float] = {}
        self.proxy_response_timing: dict[tuple[str, str], tuple[int, int, float]] = {}
        self.usage_bootstrapped: set[tuple[str, str]] = set()

    def start_message(self, key: tuple[str, str], params: dict) -> None:
        streams = self.streaming_messages.setdefault(key, {})
        item = params["item"]
        current = streams.get(item["id"])
        # A warm resume replays item/started with the text generated so far.
        if current and current.text.tell() >= len(item.get("text", "")):
            return
        measure = self.thread_settings.get(key, {}).get("summary") == "none"
        streams[item["id"]] = StreamingMessage(params, measure)

    def record_response_created(
        self, machine_id: str, thread_id: str, at: float | None = None
    ) -> None:
        self.response_created_at[(machine_id, thread_id)] = monotonic() if at is None else at

    def record_response_completed(
        self, machine_id: str, thread_id: str, tokens: int, at: float | None = None
    ) -> None:
        key = (machine_id, thread_id)
        started = self.response_created_at.pop(key, None)
        if started is None or tokens <= 0:
            return
        now = monotonic() if at is None else at
        duration_ms = round((now - started) * 1000)
        if duration_ms >= 500:
            self.proxy_response_timing[key] = (tokens, duration_ms, now)

    def consume_response_timing(
        self, key: tuple[str, str], *, now: float | None = None, max_age: float = 15.0
    ) -> tuple[int, int] | None:
        entry = self.proxy_response_timing.pop(key, None)
        if entry is None:
            return None
        tokens, duration_ms, recorded_at = entry
        current = monotonic() if now is None else now
        if current - recorded_at > max_age:
            return None
        return tokens, duration_ms

    def step_throughput(
        self, key: tuple[str, str], output_tokens: int, now: float
    ) -> tuple[int, int] | None:
        if not isinstance(output_tokens, int):
            output_tokens = 0
        if key in self.agy_output_tokens:
            # ACP turnUsage is cumulative. Advance even for steps too short to time.
            previous = self.agy_output_tokens[key]
            if output_tokens <= previous:
                return None
            self.agy_output_tokens[key] = output_tokens
            output_tokens -= previous

        started = self.step_started_at.pop(key, None)
        if timing := self.consume_response_timing(key, now=now):
            return timing
        if started is None or output_tokens <= 0:
            return None
        duration_ms = round((now - started) * 1000)
        return (output_tokens, duration_ms) if duration_ms >= 500 else None

    def clear_step_timing(self, key: tuple[str, str]) -> None:
        self.active_step_tools.pop(key, None)
        self.step_started_at.pop(key, None)
        self.agy_output_tokens.pop(key, None)
        self.response_created_at.pop(key, None)
        self.proxy_response_timing.pop(key, None)

    async def apply_event(self, machine_id, method, params):
        if method == "thread/deleted" and self.database:
            await self.database.run(self.apply, machine_id, method, params)
        else:
            self.apply(machine_id, method, params)

    async def apply_response(self, machine_id, method, params, result):
        if method == "thread/delete" and self.database:
            await self.database.run(self.apply_result, machine_id, method, params, result)
        else:
            self.apply_result(machine_id, method, params, result)

    def clear_retry(self, key):
        self.retrying_turns.pop(key, None)
        self.upstream_errors.pop(key, None)

    def add_upstream_details(self, key, turn_id, error):
        upstream = self.upstream_errors.get(key)
        if not error or not upstream or upstream["turnId"] != turn_id:
            return
        details = error.get("additionalDetails") or ""
        for part in (upstream.get("message"), upstream.get("additionalDetails")):
            if part and part not in (error.get("message") or "") and part not in details:
                details = f"{details}\n{part}" if details else part
        if details:
            error["additionalDetails"] = details

    def apply(self, machine_id: str, method: str, params: dict) -> None:
        thread_id = params.get("threadId") or params.get("thread", {}).get("id")
        key = (machine_id, thread_id)
        if method == "nexus/upstream/changed":
            if params.get("error"):
                self.retrying_turns[key] = {"turnId": params["turnId"], **params["error"]}
                self.upstream_errors[key] = self.retrying_turns[key]
            else:
                self.clear_retry(key)
        elif method == "error":
            self.add_upstream_details(key, params.get("turnId"), params.get("error"))
            if params.get("willRetry"):
                previous = self.retrying_turns.get(key, {})
                if previous.get("turnId") != params.get("turnId"):
                    previous = {}
                self.retrying_turns[key] = {
                    **previous,
                    **params.get("error", {}),
                    "turnId": params.get("turnId"),
                }
            else:
                # The failed turn follows the error notification and needs the same diagnostics.
                self.retrying_turns.pop(key, None)
        elif (
            method
            in {
                "turn/started",
                "turn/completed",
                "thread/closed",
                "thread/archived",
                "thread/deleted",
                "thread/reverted",
            }
            or (
                method in {"item/started", "item/completed"}
                and params["item"]["type"] in {"agentMessage", "reasoning"}
            )
            or method
            in {
                "item/agentMessage/delta",
                "item/reasoning/summaryTextDelta",
                "item/reasoning/textDelta",
            }
        ):
            if method == "turn/completed":
                self.add_upstream_details(key, params["turn"]["id"], params["turn"].get("error"))
            self.clear_retry(key)
        if method == "thread/status/changed" and params["status"].get("type") != "active":
            self.clear_retry(key)
        # thread/started is broadcast to other connections as well. Only our
        # successful start/resume/fork response establishes an observation.
        if method == "turn/started":
            self.active_turns[key] = params["turn"]["id"]
        elif method in {"turn/completed", "thread/closed"}:
            self.active_turns.pop(key, None)
        if method in {"thread/closed", "thread/archived", "thread/deleted"}:
            self.observed_threads.discard(key)
            self.recovering_turns.pop(key, None)
            fresh = self.fresh_threads.get(key)
            if method == "thread/archived" and fresh and not fresh["turns"]:
                fresh["archived"] = True
            else:
                self.fresh_threads.pop(key, None)
            self.active_turns.pop(key, None)
            self.thread_settings.pop(key, None)
            self.token_usage.pop(key, None)
            self.compaction_ids.pop(key, None)
            self.compactions_loaded.discard(key)
            self.usage_bootstrapped.discard(key)
        if method == "thread/unarchived" and key in self.fresh_threads:
            self.fresh_threads[key]["archived"] = False
        if method == "thread/reverted":
            self.fresh_threads.pop(key, None)
            self.active_turns.pop(key, None)
            self.token_usage.pop(key, None)
            self.compaction_ids.pop(key, None)
            self.compactions_loaded.discard(key)
            self.usage_bootstrapped.discard(key)
        if method == "thread/settings/updated":
            self.remember_settings(key, params["threadSettings"])
        elif method == "thread/goal/updated":
            self.goals[key] = deepcopy(params["goal"])
            self.goal_support[key] = True
        elif method == "thread/goal/cleared":
            self.goals[key] = None
        elif method == "thread/tokenUsage/updated":
            self.token_usage[key] = deepcopy(params["tokenUsage"])
        elif method == "item/completed" and params["item"]["type"] == "contextCompaction":
            self.compaction_ids.setdefault(key, set()).add(params["item"]["id"])
        elif method == "thread/started":
            self.remember_thread(machine_id, params["thread"])
            self.remember_settings(key, params["thread"], initial=True)
        elif method == "thread/name/updated" and key in self.fresh_threads:
            self.fresh_threads[key]["name"] = params.get("threadName") or params.get("name")
        if method == "thread/name/updated" and key in self.thread_details:
            self.thread_details[key]["name"] = params.get("threadName") or params.get("name")
        if key in self.thread_details:
            if method == "thread/status/changed":
                self.thread_details[key]["status"] = params["status"]
            elif method in {"turn/started", "turn/completed", "thread/closed", "thread/archived"}:
                self.thread_details[key]["status"] = {
                    "type": "active" if method == "turn/started" else "idle"
                }
            if method in {"thread/archived", "thread/unarchived"}:
                self.thread_details[key]["archived"] = method == "thread/archived"
            if method == "thread/deleted":
                self.thread_details.pop(key)
        if method == "thread/deleted":
            self.goals.pop(key, None)
            self.goal_support.pop(key, None)
            self.last_models.pop(key, None)
            if self.database:
                with self.database.lock, self.database.connection as db:
                    db.execute("DELETE FROM thread_models WHERE machine_id=? AND thread_id=?", key)
        if key in self.fresh_threads and method in {"turn/started", "turn/completed"}:
            fresh = self.fresh_threads[key]
            turns = fresh["turns"]
            existing = next((turn for turn in turns if turn["id"] == params["turn"]["id"]), None)
            if existing:
                existing.update(deepcopy(params["turn"]))
            else:
                turns.append(deepcopy(params["turn"]))
            fresh["status"] = (
                {"type": "active", "activeFlags": []}
                if method == "turn/started"
                else {"type": "idle"}
            )
        if method == "turn/completed":
            self.remember_turns(machine_id, thread_id, [params["turn"]])
            self.fresh_threads.pop(key, None)
            self.recovering_turns.pop(key, None)

    def remember_thread(self, machine_id: str, thread: dict) -> None:
        if thread.get("status", {}).get("type") in {"idle", "notLoaded", "systemError"}:
            self.clear_retry((machine_id, thread["id"]))
        details = self.thread_details.setdefault((machine_id, thread["id"]), {})
        thread["lastCompletedAt"] = max(
            details.get("lastCompletedAt") or 0, thread.get("lastCompletedAt") or 0
        )
        # Native summaries can omit a saved name; explicit name updates clear it.
        if not thread.get("name") and details.get("name"):
            thread["name"] = details["name"]
        details.update({field: value for field, value in thread.items() if field != "turns"})

    def remember_turns(self, machine_id: str, thread_id: str, turns: list[dict]) -> None:
        completed = max((turn.get("completedAt") or 0 for turn in turns), default=0)
        if completed:
            details = self.thread_details.setdefault((machine_id, thread_id), {})
            details["lastCompletedAt"] = max(details.get("lastCompletedAt") or 0, completed)
        for turn in turns:
            self.compaction_ids.setdefault((machine_id, thread_id), set()).update(
                item["id"]
                for item in turn.get("items", [])
                if item["type"] == "contextCompaction"
                and (turn.get("status") != "inProgress" or item.get("completedAtMs") is not None)
            )
            if turn.get("status") == "inProgress":
                self.active_turns[(machine_id, thread_id)] = turn["id"]
            elif self.active_turns.get((machine_id, thread_id)) == turn["id"]:
                self.active_turns.pop((machine_id, thread_id))
            if (
                turn.get("status") != "inProgress"
                and self.retrying_turns.get((machine_id, thread_id), {}).get("turnId") == turn["id"]
            ):
                self.clear_retry((machine_id, thread_id))

    def remember_settings(self, key: tuple[str, str], source: dict, initial: bool = False) -> None:
        settings = self.thread_settings.setdefault(key, {})
        fields = {
            "model": "model",
            "reasoningEffort": "reasoningEffort",
            "effort": "reasoningEffort",
            "serviceTier": "serviceTier",
            "collaborationMode": "collaborationMode",
            "summary": "summary",
            "approvalPolicy": "approvalPolicy",
            "sandbox": "sandbox",
            "sandboxPolicy": "sandbox",
        }
        for source_field, field in fields.items():
            if source_field in source and (not initial or field not in settings):
                settings[field] = deepcopy(source[source_field])

    def remember_prefill_model(self, key: tuple[str, str], model: str) -> None:
        if model != self.last_models.get(key):
            self.last_models[key] = model
            if self.database:
                with self.database.lock, self.database.connection as db:
                    db.execute(
                        """INSERT INTO thread_models VALUES (?, ?, ?)
                        ON CONFLICT(machine_id, thread_id) DO UPDATE SET model=excluded.model""",
                        (*key, model),
                    )

    async def remember_model(self, key, model):
        if model != self.last_models.get(key):
            self.last_models[key] = model
            if self.database:
                await self.database.execute(
                    """INSERT INTO thread_models VALUES (?, ?, ?)
                    ON CONFLICT(machine_id, thread_id) DO UPDATE SET model=excluded.model""",
                    (*key, model),
                )

    def clear_machine(self, machine_id: str) -> None:
        for key in self.retrying_turns.keys() | self.upstream_errors.keys():
            if key[0] == machine_id:
                self.clear_retry(key)
        self.goals = {key: value for key, value in self.goals.items() if key[0] != machine_id}
        self.goal_support = {
            key: value for key, value in self.goal_support.items() if key[0] != machine_id
        }
        for key in list(self.active_turns):
            if key[0] == machine_id:
                self.active_turns.pop(key)
        self.observed_threads = {key for key in self.observed_threads if key[0] != machine_id}
        self.fresh_threads = {
            key: value for key, value in self.fresh_threads.items() if key[0] != machine_id
        }
        self.thread_settings = {
            key: value for key, value in self.thread_settings.items() if key[0] != machine_id
        }
        self.token_usage = {
            key: value for key, value in self.token_usage.items() if key[0] != machine_id
        }
        self.compaction_ids = {
            key: value for key, value in self.compaction_ids.items() if key[0] != machine_id
        }
        self.compactions_loaded = {key for key in self.compactions_loaded if key[0] != machine_id}
        self.streaming_messages = {
            key: value for key, value in self.streaming_messages.items() if key[0] != machine_id
        }
        self.active_step_tools = {
            key: value for key, value in self.active_step_tools.items() if key[0] != machine_id
        }
        self.step_started_at = {
            key: value for key, value in self.step_started_at.items() if key[0] != machine_id
        }
        self.agy_output_tokens = {
            key: value for key, value in self.agy_output_tokens.items() if key[0] != machine_id
        }
        self.response_created_at = {
            key: value for key, value in self.response_created_at.items() if key[0] != machine_id
        }
        self.proxy_response_timing = {
            key: value for key, value in self.proxy_response_timing.items() if key[0] != machine_id
        }
        self.usage_bootstrapped = {key for key in self.usage_bootstrapped if key[0] != machine_id}

    def forget_machine(self, machine_id: str) -> None:
        self.clear_machine(machine_id)
        self.last_models = {
            key: model for key, model in self.last_models.items() if key[0] != machine_id
        }
        if self.database:
            with self.database.lock, self.database.connection as db:
                db.execute("DELETE FROM thread_models WHERE machine_id=?", (machine_id,))
        self.recovering_turns = {
            key: turn for key, turn in self.recovering_turns.items() if key[0] != machine_id
        }
        self.thread_details = {
            key: thread for key, thread in self.thread_details.items() if key[0] != machine_id
        }

    def apply_result(self, machine_id: str, method: str, params: dict, result: dict) -> None:
        key = (machine_id, params.get("threadId"))
        if method in {"thread/goal/get", "thread/goal/set"}:
            self.goals[key] = deepcopy(result.get("goal"))
            self.goal_support[key] = True
        elif method == "thread/goal/clear":
            self.goals[key] = None
        if method == "thread/delete":
            self.apply(machine_id, "thread/deleted", params)
            return
        if method == "thread/list":
            for thread in result.get("data", []):
                thread["archived"] = bool(params.get("archived"))
                self.remember_thread(machine_id, thread)
        if method == "turn/start" and result.get("turn"):
            self.clear_retry(key)
            if params.get("summary") is not None:
                self.remember_settings(key, {"summary": params["summary"]})
            self.active_turns[(machine_id, params["threadId"])] = result["turn"]["id"]
            if key in self.fresh_threads:
                fresh = self.fresh_threads[key]
                if not any(turn["id"] == result["turn"]["id"] for turn in fresh["turns"]):
                    fresh["turns"].append(deepcopy(result["turn"]))
        if method == "thread/name/set":
            for threads in (self.fresh_threads, self.thread_details):
                if key in threads:
                    threads[key]["name"] = params["name"]
        if "thread" in result:
            thread = result["thread"]
            thread["archived"] = bool(
                thread.get("archived")
                or "archived_sessions" in (thread.get("path") or "").split("/")
            )
            self.remember_thread(machine_id, result["thread"])
            result_key = (machine_id, result["thread"]["id"])
            if method in {"thread/start", "thread/resume", "thread/fork"}:
                self.observed_threads.add(result_key)
                self.remember_settings(result_key, result)
                if summary := (params.get("config") or {}).get("model_reasoning_summary"):
                    self.remember_settings(result_key, {"summary": summary})
            self.remember_settings(result_key, result["thread"], initial=True)
            if method == "thread/start":
                self.fresh_threads[result_key] = deepcopy(result["thread"])
            full_history = (
                method == "thread/start"
                or method == "thread/read"
                and params.get("includeTurns")
                or method in {"thread/resume", "thread/fork"}
                and not params.get("excludeTurns", False)
                and not params.get("initialTurnsPage")
            )
            if full_history:
                self.compaction_ids[result_key] = set()
                self.compactions_loaded.add(result_key)
            self.remember_turns(
                machine_id, result["thread"]["id"], result["thread"].get("turns", [])
            )
            result["thread"]["lastCompletedAt"] = self.thread_details[result_key]["lastCompletedAt"]
        if method == "thread/turns/list":
            if result.get("data"):
                self.fresh_threads.pop(key, None)
            self.remember_turns(machine_id, params["threadId"], result.get("data", []))
        if method in {"thread/archive", "thread/unsubscribe"}:
            self.observed_threads.discard(key)
            self.streaming_messages.pop(key, None)
            fresh = self.fresh_threads.get(key)
            if method == "thread/archive" and fresh and not fresh["turns"]:
                fresh["archived"] = True
            else:
                self.fresh_threads.pop(key, None)
            self.active_turns.pop(key, None)
            self.usage_bootstrapped.discard(key)
        if method == "thread/unarchive" and key in self.fresh_threads:
            self.fresh_threads[key]["archived"] = False
