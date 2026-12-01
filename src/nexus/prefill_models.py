"""Recover the model in the latest saved native inference context."""

import asyncio
import json


def read_context(path, end=None):
    """Scan backwards so large tool histories need only a few tail blocks."""
    with open(path, "rb") as source:
        position = source.seek(0, 2)
        if end is not None:
            position = min(position, end)
        pending = b""
        while position:
            size = min(position, 65536)
            position -= size
            source.seek(position)
            lines = (source.read(size) + pending).split(b"\n")
            pending = lines.pop(0) if position else b""
            for line in reversed(lines):
                if not line:
                    continue
                record = json.loads(line)
                if record["type"] in {"turn_context", "session_meta"}:
                    return record["payload"]
    return {}


async def saved_prefill_model(service, machine_id, thread):
    path = thread.get("path")
    end = None
    while path:
        if path.endswith(".zst"):
            _, data = await service.message_history.read(machine_id, path, end)
            context = next(
                (
                    record["payload"]
                    for line in reversed(data.splitlines())
                    if (record := json.loads(line))["type"] in {"turn_context", "session_meta"}
                ),
                {},
            )
        elif service.machine(machine_id).get("transport") == "ssh":
            script = ('head -c "$2" -- "$1"' if end is not None else 'cat -- "$1"') + (
                " | "
                'grep -E \'"type"[[:space:]]*:[[:space:]]*"(turn_context|session_meta)"\' | '
                "tail -n 1"
            )
            result = await service.commands.execute(
                machine_id,
                ["sh", "-c", script, "nexus-prefill-model", path, str(end or 0)],
                thread["cwd"],
            )
            if result["exitCode"] or not result["stdout"].strip():
                return None
            context = json.loads(result["stdout"])["payload"]
        else:
            try:
                context = await asyncio.to_thread(read_context, path, end)
            except FileNotFoundError:
                # A newly started conversation has no rollout until its first turn.
                return None
        if model := context.get("model"):
            return model
        if not (boundary := context.get("history_base")):
            return None
        path = await service.message_history.ancestor_path(machine_id, path, boundary["thread_id"])
        end = boundary["end_byte_offset"]
    return None
