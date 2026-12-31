"""Interrupt active turns on the local Codex daemon once weekly quota exceeds 80%.

Run with uv run python scripts/watch-weekly-quota.py. Use --dry-run to inspect once.
"""

import argparse
import asyncio
import logging

from nexus.errors import NexusError
from nexus.runtime import RuntimeConnection

INTERVAL = 30


def weekly_remaining(usage):
    bucket = (usage.get("rateLimitsByLimitId") or {}).get("codex") or usage.get("rateLimits") or {}
    if bucket.get("limitId") not in (None, "codex"):
        raise NexusError("未读到 Codex 额度")
    for key in ("primary", "secondary"):
        window = bucket.get(key)
        if window and window.get("windowDurationMins") == 7 * 24 * 60:
            used = window.get("usedPercent")
            if type(used) in (int, float) and 0 <= used <= 100:
                return 100 - used
    raise NexusError("未读到 Codex 每周额度")


async def active_turn(client, thread_id):
    thread = (await client.rpc("thread/read", {"threadId": thread_id}))["thread"]
    if thread["status"]["type"] != "active":
        return None
    page = await client.rpc(
        "thread/turns/list",
        {"threadId": thread_id, "limit": 1, "itemsView": "notLoaded", "sortDirection": "desc"},
    )
    for turn in page["data"]:
        if turn["status"] in {"inProgress", "active"}:
            return {"threadId": thread_id, "turnId": turn["id"]}


async def loaded_threads(client):
    ids = []
    cursor = None
    while True:
        page = await client.rpc("thread/loaded/list", {"cursor": cursor})
        ids.extend(page["data"])
        cursor = page.get("nextCursor")
        if not cursor:
            return ids


async def interrupt_active(client, ids, dry_run):
    async def interrupt(thread_id):
        try:
            target = await active_turn(client, thread_id)
            if not target:
                return False
            if not dry_run:
                await client.rpc("turn/interrupt", target)
            logging.info("%s %s", "运行中" if dry_run else "已请求中断", thread_id)
            return True
        except NexusError as error:
            logging.error("处理会话 %s 失败，%s", thread_id, error)
            return None

    results = await asyncio.gather(*(interrupt(tid) for tid in ids))
    failures = results.count(None)
    logging.info(
        "检查 %d 个会话，%s %d 个，失败 %d 个",
        len(ids),
        "运行中" if dry_run else "已请求中断",
        results.count(True),
        failures,
    )
    return failures == 0


async def watch(dry_run):
    while True:
        client = RuntimeConnection(
            {"id": "local"}, lambda *_: None, lambda *_: None, lambda *_: None
        )
        try:
            await client.connect()
            while True:
                remaining = weekly_remaining(await client.rpc("account/rateLimits/read", {}))
                logging.info("Codex 每周剩余额度 %g%%", remaining)
                if dry_run or remaining > 80:
                    ids = await loaded_threads(client)
                    return await interrupt_active(client, ids, dry_run)
                await asyncio.sleep(INTERVAL)
        except (NexusError, OSError) as error:
            if dry_run:
                raise
            logging.warning("%s，%s 秒后重试", error, INTERVAL)
        finally:
            await client.close()
        await asyncio.sleep(INTERVAL)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", action="store_true", help="只查看当前额度和运行中的会话")
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    if not asyncio.run(watch(parser.parse_args().dry_run)):
        raise SystemExit(1)
