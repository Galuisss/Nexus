"""Translate ACP session updates and session/load replay into Nexus turns."""

from time import time


def tool_item(update, previous):
    status = update.get("status")
    item = {
        **previous,
        "id": update["toolCallId"],
        "status": status if status in ("failed", "completed") else "inProgress",
    }
    args = update.get("rawInput") or update.get("args") or {}
    output = update.get("rawOutput")
    if update.get("name") == "call_mcp_tool" or item.get("type") == "mcpToolCall":
        item.update(
            type="mcpToolCall",
            server=args.get("ServerName", item.get("server")),
            tool=args.get("ToolName", item.get("tool")),
            arguments=args.get("Arguments", item.get("arguments")),
        )
        if output is not None:
            item["result"] = output
    elif update.get("name") == "run_command" or item.get("type") == "commandExecution":
        item.update(
            type="commandExecution",
            command=args.get("CommandLine") or item.get("command") or update.get("title"),
            cwd=args.get("Cwd") or item.get("cwd"),
        )
        if isinstance(output, dict):
            item.update(aggregatedOutput=output.get("output"), exitCode=output.get("exit_code"))
    else:
        item.update(
            type="dynamicToolCall",
            tool=update.get("name") or item.get("tool") or update.get("title"),
            arguments=args or item.get("arguments"),
        )
        if output is not None or update.get("content"):
            item["result"] = output if output is not None else update["content"]
    return item


def usage(update):
    raw = update.get("_meta", {}).get("antigravity", {}).get("turnUsage", {})
    counts = {
        "inputTokens": raw.get("inputTokens", 0),
        "cachedInputTokens": raw.get("cachedReadTokens", 0),
        "outputTokens": raw.get("outputTokens", 0),
        "reasoningOutputTokens": raw.get("thoughtTokens", 0),
        "totalTokens": update.get("used", 0),
    }
    return {
        "modelContextWindow": update.get("size"),
        "last": counts,
        "total": {**counts, "totalTokens": raw.get("totalTokens", counts["totalTokens"])},
    }


class Transcript:
    def __init__(self):
        self.turns = []
        self.streaming = None
        self.tools = {}

    def begin(self, content, metadata):
        number = len(self.turns) + 1
        turn = {"id": f"turn-{number}", "status": "completed", "itemsView": "full", **metadata}
        user = {"type": "userMessage", "id": f"user-{number}", "content": content}
        if client := turn.pop("clientId", None):
            user["clientId"] = client
        turn["items"] = [user]
        self.turns.append(turn)
        return turn

    def replay(self, update, metadata):
        if update["sessionUpdate"] == "user_message_chunk":
            content = update["content"]
            if content["type"] == "image":
                content = {
                    "type": "image",
                    "url": f"data:{content['mimeType']};base64,{content['data']}",
                }
            if (
                self.turns
                and len(self.turns[-1]["items"]) == 1
                and self.turns[-1]["items"][0]["type"] == "userMessage"
                and (
                    content["type"] == "image"
                    or self.turns[-1]["items"][0]["content"][-1]["type"] == "image"
                )
            ):
                self.turns[-1]["items"][0]["content"].append(content)
            else:
                self.finish_message()
                self.begin([content], metadata.get(str(len(self.turns) + 1), {}))
        elif update["sessionUpdate"] in ("tool_call", "tool_call_update", "agent_message_chunk"):
            # Native subagents can start directly with work, without a user message.
            if not self.turns:
                self.turns.append(
                    {"id": "inherited", "status": "completed", "itemsView": "full", "items": []}
                )
            self.apply(update)

    def finish_message(self, phase="final_answer"):
        if not self.streaming:
            return []
        item = self.streaming
        self.streaming = None
        item["phase"] = phase
        return [("item/completed", {"item": item})]

    def apply(self, update):
        kind = update["sessionUpdate"]
        events = []
        items = self.turns[-1]["items"]
        if kind == "agent_message_chunk" and (delta := update["content"].get("text")):
            identifier = (
                update.get("messageId")
                or (self.streaming or {}).get("id")
                or f"message-{len(self.turns)}-{len(items)}"
            )
            if self.streaming and self.streaming["id"] != identifier:
                events += self.finish_message("commentary")
            if not self.streaming:
                self.streaming = {"id": identifier, "type": "agentMessage", "text": ""}
                items.append(self.streaming)
                events.append(("item/started", {"item": self.streaming.copy()}))
            self.streaming["text"] += delta
            events.append(("item/agentMessage/delta", {"itemId": identifier, "delta": delta}))
        elif kind in ("tool_call", "tool_call_update"):
            events += self.finish_message("commentary")
            key = update["toolCallId"]
            previous = self.tools.get(key)
            item = tool_item(update, previous or {})
            if previous:
                previous.update(item)
            else:
                items.append(item)
                self.tools[key] = item
            if not previous:
                events.append(("item/started", {"item": item.copy()}))
            if item["status"] != "inProgress":
                events.append(("item/completed", {"item": item.copy()}))
        elif kind == "usage_update":
            events.append(("thread/tokenUsage/updated", {"tokenUsage": usage(update)}))
        return events

    def finish(self, status, error=None):
        turn = self.turns[-1]
        events = self.finish_message()
        for item in turn["items"]:
            if item.get("status") == "inProgress":
                item["status"] = "failed" if error else "completed"
                events.append(("item/completed", {"item": item.copy()}))
        turn.update(
            status=status,
            completedAt=int(time()),
            durationMs=round((time() - turn["startedAt"]) * 1000),
            error=error,
        )
        events.append(("turn/completed", {"turn": turn}))
        return events
