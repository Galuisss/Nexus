"""Read the visible record prefix fixed by Codex's saved fork boundary."""

import asyncio
import json
from copy import deepcopy

import zstandard
from openai_codex.types import ThreadTokenUsage

from .errors import NexusError
from .message_history import (
    MessageHistory,
    _decompress_zst,
    _open_local,
)
from .message_history import (
    logger as rollout_logger,
)

MAX_FROZEN_ITEMS = 200
TAIL_SCAN_THRESHOLD = 2 * 1024 * 1024
USAGE_SCAN_CHUNK = 65536
TAIL_FIND_CHUNK = 1024 * 1024


def _is_local_history(service, machine_id: str) -> bool:
    history = getattr(service, "message_history", None)
    if not isinstance(history, MessageHistory) or "read" in getattr(history, "__dict__", {}):
        return False
    machine = history._machine(machine_id)
    return machine is not None and not machine.get("demo") and machine.get("transport") != "ssh"


def _token_usage_from_record(record: dict) -> dict | None:
    payload = record.get("payload", {})
    if (
        record.get("type") == "event_msg"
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
    return None


def _scan_usage_bytes(data: bytes) -> tuple[dict | None, dict | None]:
    lines = data.splitlines()
    if not lines:
        return None, None
    last_index = len(lines)
    for number in range(last_index, 0, -1):
        line = lines[number - 1]
        if number != last_index and b'"token_count"' not in line:
            continue
        try:
            record = json.loads(line)
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            rollout_logger.warning("Skipping invalid rollout record at line %d: %s", number, exc)
            continue
        if usage := _token_usage_from_record(record):
            return usage, None
    for number, line in enumerate(lines, 1):
        try:
            record = json.loads(line)
            return None, record.get("payload", {}).get("history_base")
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            rollout_logger.warning("Skipping invalid rollout record at line %d: %s", number, exc)
    return None, None


def _scan_usage_local(path: str, end: int | None) -> tuple[str, dict | None, dict | None]:
    actual, stream = _open_local(path)
    with stream:
        if actual.endswith(".zst"):
            usage, boundary = _scan_usage_bytes(_decompress_zst(stream, end))
            return actual, usage, boundary
        position = stream.seek(0, 2)
        if end is not None:
            position = min(position, max(0, end))
        pending = b""
        is_tail = True
        while position > 0:
            size = min(position, USAGE_SCAN_CHUNK)
            position -= size
            stream.seek(position)
            lines = (stream.read(size) + pending).split(b"\n")
            pending = lines.pop(0) if position else b""
            for line in reversed(lines):
                if not line:
                    continue
                check_tail = is_tail
                is_tail = False
                if not check_tail and b'"token_count"' not in line:
                    continue
                try:
                    record = json.loads(line)
                except (json.JSONDecodeError, UnicodeDecodeError) as exc:
                    rollout_logger.warning("Skipping invalid rollout record: %s", exc)
                    continue
                if usage := _token_usage_from_record(record):
                    return actual, usage, None
        stream.seek(0)
        first = stream.readline() if end is None else stream.readline(max(0, end))
        first = first.rstrip(b"\r\n")
        if not first:
            return actual, None, None
        try:
            boundary = json.loads(first).get("payload", {}).get("history_base")
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            rollout_logger.warning("Skipping invalid rollout record at line 1: %s", exc)
            boundary = None
        return actual, None, boundary


async def frozen_usage(service, machine_id: str, thread: dict) -> dict | None:
    end = None
    path = thread.get("path")
    local = _is_local_history(service, machine_id)
    while path:
        if local:
            path, usage, boundary = await asyncio.to_thread(_scan_usage_local, path, end)
        else:
            path, data = await service.message_history.read(machine_id, path, end)
            usage, boundary = await asyncio.to_thread(_scan_usage_bytes, data)
        if usage is not None:
            return usage
        if not boundary:
            return None
        path = await service.message_history.ancestor_path(machine_id, path, boundary["thread_id"])
        end = boundary["end_byte_offset"]
    return None


def _extract_turn_records_from_lines(
    lines, *, stop_at_side_boundary: bool
) -> tuple[dict[str, dict[str, dict]], dict[str, tuple[str | None, dict]]]:
    turns: dict[str, dict[str, dict]] = {}
    pending: dict[str, tuple[str | None, dict]] = {}
    current = None
    for number, raw in enumerate(lines, 1):
        line = raw.rstrip(b"\r\n")
        if not line:
            continue
        try:
            record = json.loads(line)
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            rollout_logger.warning("Skipping invalid rollout record at line %d: %s", number, exc)
            continue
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


def _extract_turn_records(
    data: bytes, *, stop_at_side_boundary: bool
) -> tuple[dict[str, dict[str, dict]], dict[str, tuple[str | None, dict]]]:
    return _extract_turn_records_from_lines(
        data.splitlines(), stop_at_side_boundary=stop_at_side_boundary
    )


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


def _read_first_line_local(path: str) -> tuple[str, bytes]:
    actual, stream = _open_local(path)
    with stream:
        if actual.endswith(".zst"):
            with zstandard.ZstdDecompressor().stream_reader(stream) as reader:
                chunks = []
                while True:
                    chunk = reader.read(USAGE_SCAN_CHUNK)
                    if not chunk:
                        break
                    nl = chunk.find(b"\n")
                    if nl != -1:
                        chunks.append(chunk[:nl])
                        break
                    chunks.append(chunk)
                return actual, b"".join(chunks).rstrip(b"\r")
        return actual, stream.readline().rstrip(b"\r\n")


def _rfind_in_file(
    stream, needle: bytes, search_end: int, chunk_size: int = TAIL_FIND_CHUNK
) -> int:
    overlap = len(needle) - 1
    pos = search_end
    while pos > 0:
        read_start = max(0, pos - chunk_size)
        read_end = min(search_end, pos + overlap)
        stream.seek(read_start)
        buf = stream.read(read_end - read_start)
        idx = buf.rfind(needle)
        if idx != -1:
            return read_start + idx
        pos = read_start
    return -1


def _find_line_start(stream, offset: int, chunk_size: int = USAGE_SCAN_CHUNK) -> int:
    pos = offset
    while pos > 0:
        read_start = max(0, pos - chunk_size)
        stream.seek(read_start)
        buf = stream.read(pos - read_start)
        nl = buf.rfind(b"\n")
        if nl != -1:
            return read_start + nl + 1
        pos = read_start
    return 0


def _iter_limited_lines(stream, start: int, limit: int):
    stream.seek(start)
    remaining = max(0, limit - start)
    while remaining > 0:
        line = stream.readline(remaining)
        if not line:
            break
        remaining -= len(line)
        yield line


def _scan_latest_turn_local(
    path: str, end: int | None, *, stop_at_side_boundary: bool
) -> tuple[str | None, str | None, dict[str, dict[str, dict]], dict[str, tuple[str | None, dict]]]:
    actual, stream = _open_local(path)
    with stream:
        if actual.endswith(".zst"):
            data = _decompress_zst(stream, end)
            if not data:
                return None, None, {}, {}
            first = data.splitlines()[0]
            parent_id = json.loads(first)["payload"].get("id")
            latest, turns, pending = _scan_latest_turn(
                data, stop_at_side_boundary=stop_at_side_boundary
            )
            return parent_id, latest, turns, pending
        first = stream.readline() if end is None else stream.readline(max(0, end))
        first = first.rstrip(b"\r\n")
        if not first:
            return None, None, {}, {}
        parent_id = json.loads(first)["payload"].get("id")
        file_size = stream.seek(0, 2)
        limit = file_size if end is None else min(file_size, max(0, end))
        if not stop_at_side_boundary and limit > TAIL_SCAN_THRESHOLD:
            search_end = limit
            while search_end > 0:
                marker = _rfind_in_file(stream, b'"task_started"', search_end)
                if marker == -1:
                    break
                chunk_start = _find_line_start(stream, marker)
                turns, pending = _extract_turn_records_from_lines(
                    _iter_limited_lines(stream, chunk_start, limit),
                    stop_at_side_boundary=False,
                )
                latest = _latest_turn_id(turns, pending)
                if latest is not None:
                    return parent_id, latest, turns, pending
                search_end = chunk_start
        turns, pending = _extract_turn_records_from_lines(
            _iter_limited_lines(stream, 0, limit),
            stop_at_side_boundary=stop_at_side_boundary,
        )
        return parent_id, _latest_turn_id(turns, pending), turns, pending


async def frozen_context(
    service, machine_id: str, thread: dict, fallback: list[dict]
) -> list[dict]:
    if not thread.get("path"):
        return fallback

    parent_id = thread["id"]
    if _is_local_history(service, machine_id):
        actual_path, first_line = await asyncio.to_thread(_read_first_line_local, thread["path"])
        if not first_line:
            return fallback
        meta = json.loads(first_line)["payload"]
        if boundary := meta.get("history_base"):
            path = await service.message_history.ancestor_path(
                machine_id, actual_path, boundary["thread_id"]
            )
            end = boundary["end_byte_offset"]
            ancestor_id, latest, turns, pending = await asyncio.to_thread(
                _scan_latest_turn_local, path, end, stop_at_side_boundary=False
            )
            if ancestor_id is not None:
                parent_id = ancestor_id
        else:
            _, latest, turns, pending = await asyncio.to_thread(
                _scan_latest_turn_local, actual_path, None, stop_at_side_boundary=True
            )
    else:

        async def read(path: str, end: int | None = None) -> bytes:
            if end is None:
                return (await service.message_history.read(machine_id, path))[1]
            return (await service.message_history.read(machine_id, path, end))[1]

        data = await read(thread["path"])
        if not data:
            return fallback
        meta = json.loads(data.splitlines()[0])["payload"]
        if boundary := meta.get("history_base"):
            path = await service.message_history.ancestor_path(
                machine_id, thread["path"], boundary["thread_id"]
            )
            end = boundary["end_byte_offset"]
            data = (await read(path, end))[:end]
            if not data:
                return fallback
            parent_id = json.loads(data.splitlines()[0])["payload"]["id"]

        latest, turns, pending = await asyncio.to_thread(
            _scan_latest_turn, data, stop_at_side_boundary=not boundary
        )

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
