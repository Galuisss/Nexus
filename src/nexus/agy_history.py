"""ACP fork points, retained turn metadata and replacement inputs."""

from copy import deepcopy

from .errors import NexusError


def turn_index(turns, turn_id):
    for index, turn in enumerate(turns):
        if turn["id"] == turn_id:
            return index
    raise NexusError("找不到这个轮次，请刷新会话", status_code=404)


def fork_point(turns, params):
    """Return a retained turn count and the native assistant message at the boundary."""
    item_id = params.get("lastItemId")
    turn_id = params.get("turnId")
    last = params.get("lastTurnId")
    before = params.get("beforeTurnId")
    if bool(item_id) != bool(turn_id) or sum(map(bool, (turn_id, last, before))) > 1:
        raise NexusError("消息分叉需要 turnId 和 lastItemId，并单独使用这一边界")
    if before:
        count = turn_index(turns, before)
    elif last or turn_id:
        count = turn_index(turns, last or turn_id) + 1
    else:
        return len(turns), None
    if not count:
        return 0, None
    items = turns[count - 1]["items"]
    if item_id:
        message = next((item for item in items if item["id"] == item_id), None)
    else:
        message = items[-1] if items else None
    if not message or message["type"] != "agentMessage" or not message.get("id"):
        raise NexusError("请从已完成的助手回复分叉", status_code=409)
    return count, message["id"]


def retained_metadata(turns, count):
    return {key: deepcopy(value) for key, value in turns.items() if int(key) <= count}


def replacement(turn, item_id, body, *, edit):
    user = next((item for item in turn["items"] if item["type"] == "userMessage"), None)
    if not user or (edit and user["id"] != item_id):
        raise NexusError("找不到这条用户消息，请刷新会话", status_code=404)
    if (
        item_id
        and not edit
        and not any(
            item["id"] == item_id and item["type"] == "agentMessage" for item in turn["items"]
        )
    ):
        raise NexusError("请从已完成的助手回复分叉", status_code=409)
    inputs = deepcopy(user["content"])
    if edit:
        text = body.get("text")
        if not isinstance(text, str):
            raise NexusError("编辑消息需要 turnId 和 text")
        attachments = [item for item in inputs if item["type"] != "text"]
        attachments.extend(body.get("attachments") or [])
        if not text.strip() and not attachments:
            raise NexusError("消息内容不能为空")
        inputs = ([{"type": "text", "text": text}] if text.strip() else []) + attachments
    return {**body, "input": inputs}
