"""Read the visible record prefix fixed by Codex's saved fork boundary."""

import json
from copy import deepcopy

from openai_codex.types import ThreadTokenUsage

from .errors import NexusError
from .message_history import rollout_records

MAX_FROZEN_ITEMS = 200
TAIL_SCAN_THRESHOLD = 2 * 1024 * 1024


async def frozen_usage(service, machine_id: str, thread: dict) -> dict | None:
    end = None
    path = thread.get("path")
    while path:
        path, data = await service.message_history.read(machine_id, path, end)
        records = rollout_records(data)
        for record in reversed(records):
            payload = record.get("payload", {})
            if (
                record["type"] == "event_msg"
                and payload.get("type") == "token_count"
                and payload.get("info")
            ):
                info = payload["info"]
                return ThreadTokenUsage.model_validate(
                    {
                        "total": info["total_token_usage"],
                        "last": info["last_token_usage"],
                        "model_context_window": info.get("model_context_window"),
                    }
                ).model_dump(by_alias=True, exclude_none=True)
        boundary = records[0]["payload"].get("history_base")
        if not boundary:
            return None
        path = await service.message_history.ancestor_path(machine_id, path, boundary["thread_id"])
        end = boundary["end_byte_offset"]
    return None


def _extract_turn_records(
    data: bytes, *, stop_at_side_boundary: bool
) -> tuple[dict[str, dict[str, dict]], dict[str, tuple[str | None, dict]]]:
    turns: dict[str, dict[str, dict]] = {}
    pending: dict[str, tuple[str | None, dict]] = {}
    current = None
    for record in rollout_records(data):
        payload = record.get("payload", {})
        if record["type"] == "event_msg":
            if payload.get("type") == "task_started":
                current = payload["turn_id"]
                turns.setdefault(current, {})
            elif payload.get("type") == "item_completed":
                turn_id = payload["turn_id"]
                item = payload["item"]
                turns.setdefault(turn_id, {})[item["id"]] = item
        elif record["type"] == "response_item":
            kind = payload.get("type")
            if (
                stop_at_side_boundary
                and kind == "message"
                and payload.get("role") == "developer"
                and any(
                    "<side_conversation>" in part.get("text", "")
                    for part in payload.get("content", [])
                )
            ):
                break
            if kind in {"function_call", "custom_tool_call"}:
                pending[payload["call_id"]] = (current, payload)
            elif kind in {"function_call_output", "custom_tool_call_output"}:
                # Injected messages such as goal_objective have no matching call.
                pending.pop(payload.get("call_id"), None)
    return turns, pending


def _latest_turn_id(
    turns: dict[str, dict[str, dict]], pending: dict[str, tuple[str | None, dict]]
) -> str | None:
    return next(
        (
            turn_id
            for turn_id in reversed(turns)
            if turns[turn_id] or any(turn == turn_id for turn, _ in pending.values())
        ),
        None,
    )


def _scan_latest_turn(
    data: bytes, *, stop_at_side_boundary: bool
) -> tuple[str | None, dict[str, dict[str, dict]], dict[str, tuple[str | None, dict]]]:
    if not stop_at_side_boundary and len(data) > TAIL_SCAN_THRESHOLD:
        search_end = len(data)
        while search_end > 0:
            marker = data.rfind(b'"task_started"', 0, search_end)
            if marker == -1:
                break
            line_start = data.rfind(b"\n", 0, marker)
            chunk_start = 0 if line_start == -1 else line_start + 1
            turns, pending = _extract_turn_records(data[chunk_start:], stop_at_side_boundary=False)
            latest = _latest_turn_id(turns, pending)
            if latest is not None:
                return latest, turns, pending
            search_end = chunk_start
    turns, pending = _extract_turn_records(data, stop_at_side_boundary=stop_at_side_boundary)
    return _latest_turn_id(turns, pending), turns, pending


async def frozen_context(
    service, machine_id: str, thread: dict, fallback: list[dict]
) -> list[dict]:
    if not thread.get("path"):
        return fallback

    async def read(path: str, end: int | None = None) -> bytes:
        if end is None:
            return (await service.message_history.read(machine_id, path))[1]
        return (await service.message_history.read(machine_id, path, end))[1]

    data = await read(thread["path"])
    meta = json.loads(data.splitlines()[0])["payload"]
    parent_id = thread["id"]
    if boundary := meta.get("history_base"):
        path = await service.message_history.ancestor_path(
            machine_id, thread["path"], boundary["thread_id"]
        )
        end = boundary["end_byte_offset"]
        data = (await read(path, end))[:end]
        parent_id = json.loads(data.splitlines()[0])["payload"]["id"]

    latest, turns, pending = _scan_latest_turn(data, stop_at_side_boundary=not boundary)
    if latest is None:
        return fallback

    raw_items: list[dict] | None = None
    if len(turns[latest]) > MAX_FROZEN_ITEMS:
        try:
            page = await service.rpc(
                machine_id,
                "thread/items/list",
                {"threadId": parent_id, "limit": MAX_FROZEN_ITEMS, "sortDirection": "desc"},
            )
            candidates = [
                item for item in reversed(page.get("data") or []) if item.get("id") in turns[latest]
            ]
            if candidates:
                raw_items = candidates
        except Exception:
            raw_items = None

    if raw_items is None:
        cursor = None
        while True:
            page = await service.rpc(
                machine_id,
                "thread/turns/list",
                {
                    "threadId": parent_id,
                    "limit": 10,
                    "itemsView": "full",
                    "sortDirection": "desc",
                    "cursor": cursor,
                },
            )
            turn = next((turn for turn in page["data"] if turn["id"] == latest), None)
            if turn is not None:
                break
            cursor = page.get("nextCursor")
            if not cursor:
                raise NexusError("找不到侧聊分叉位置对应的原始轮次", status_code=409)
        raw_items = turn["items"]

    items = []
    for item in raw_items:
        if saved := turns[latest].get(item["id"]):
            item = deepcopy(item)
            if item["type"] == "commandExecution":
                item["aggregatedOutput"] = saved.get("aggregated_output", "")
                item["exitCode"] = saved.get("exit_code")
                item["status"] = saved["status"]
            items.append(item)
    if len(items) > MAX_FROZEN_ITEMS:
        items = items[-MAX_FROZEN_ITEMS:]
    ids = {item["id"] for item in items}
    for call_id, (turn_id, call) in pending.items():
        if turn_id == latest and call_id not in ids:
            items.append(
                {
                    "id": call_id,
                    "type": "functionCall",
                    "name": call["name"],
                    "arguments": call.get("arguments", call.get("input")),
                    "status": "inProgress",
                }
            )
    return [{"id": latest, "items": items}]
