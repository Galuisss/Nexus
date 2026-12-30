"""Discover Antigravity child conversations without importing them as root sessions."""

import asyncio
import re

from .acp import cli
from .errors import NexusError

# ACP session/list omits children. The CLI's read-only preview prints the
# parent/child tree, while conversations list supplies each child's status.
CHILD = re.compile(r"^\s*[├└]─\s+([\da-f-]{36})\s+.*?\s+subagent\s+(.+)$", re.M)
STATUS = re.compile(r"^([\da-f-]{36})\s+.*?\d\d:\d\d\s+(\w+)\s+", re.M)


async def children(machine, session_id):
    tree, listing = await asyncio.gather(
        cli(machine, "conversations", "clean", "--dry-run", session_id),
        cli(machine, "conversations", "list", "--limit", "0"),
    )
    statuses = dict(STATUS.findall(listing))
    return [
        (sid, title.strip(), statuses.get(sid) == "active") for sid, title in CHILD.findall(tree)
    ]


def agent_row(thread):
    state = thread.summary()
    settings = thread.settings or thread.metadata.get("settings", {})
    return {
        **state,
        "isRoot": not thread.parent,
        "parentThreadId": thread.parent,
        "depth": 1 if thread.parent else 0,
        "agentPath": state.get("agentPath", "/root"),
        "model": settings.get("model"),
        "reasoningEffort": settings.get("reasoningEffort"),
        "running": bool(thread.task or state.get("externalRunning")),
    }


async def update_running(host, tid, settings):
    if not settings or settings.keys() - {"model", "reasoningEffort", "effort", "agyMode"}:
        raise NexusError("Antigravity 不支持此操作", status_code=409)
    tree = await host.agents(tid)
    targets = [
        host.threads[agent["id"]]
        for agent in tree["data"]
        if not agent["isRoot"] and agent["running"]
    ]
    if any(not target.task for target in targets):
        raise NexusError("此任务由外部 agy 进程运行", status_code=409)
    for thread in targets:
        await thread.change(settings, [])
    return {
        "machineId": host.mid,
        "rootThreadId": tree["rootThreadId"],
        "updated": len(targets),
        "threadIds": [t.tid for t in targets],
        "settings": settings,
    }
