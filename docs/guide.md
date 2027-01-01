# User guide

## Startup and access

The control machine needs Python 3.11+ and [uv](https://docs.astral.sh/uv/). Interactive terminals also need Node.js 22+; xterm/headless and SerializeAddon are bundled. Execution machines need Codex CLI 0.169.0+ with OAuth configured.

```bash
uv sync
uv run nexus serve --data-dir .nexus
```

Open <http://127.0.0.1:8765>. The server listens on `0.0.0.0:8765` by default. Nexus is designed for a single owner and trusted devices; the network controls access to its endpoints.

Optional startup arguments:

- `--host 127.0.0.1`: allow local access only.
- `--tailscale-only`: listen on Tailscale and loopback addresses; mutually exclusive with `--host`.
- `--allow-url https://nexus.example.com`: register a custom domain or reverse proxy URL; repeat as needed.
- `--demo --data-dir .nexus-demo --port 8766`: start an interactive demo.
- `--demo-config /path/to/scene.json`: start a demo with a custom scene.

## Connecting machines

The local machine is connected by default. Add remote machines in the web interface. The control machine needs non-interactive SSH access, and the remote machine needs Bash and a configured Codex installation. SSH uses the system configuration; hosts can be IP addresses, domain names, or SSH aliases.

You can also edit and import the [example configuration](../config.example.json). Machines with matching names are updated:

```bash
uv run nexus import-machines config.example.json
```

Use the + button beside a machine to add a project directory, then create or open a session. Removing a project stops tracking it and preserves its files, history, and running tasks. Unexpected disconnections retry automatically; manual disconnection stops retries.

## Starting at boot

On Linux, install a systemd user service as the regular user running Nexus:

```bash
uv run nexus service install --data-dir .nexus
uv run nexus service enable
```

`install` accepts the same network arguments. `enable` starts the service immediately and enables startup at boot. Some systems require `sudo loginctl enable-linger "$USER"` first.

Use the `uv run nexus service` subcommands `status` to check the service, `logs -f` to follow logs, and `disable` to stop it and disable startup at boot. After changing startup arguments, rerun `install`, then `restart`. Proxy and other environment settings live in `~/.config/nexus/service.env`.

Logs include HTTP requests taking at least one second, SSE connection lifetimes, client connection transitions, and SQLite queue, lock, query and commit waits of at least 100ms. Event-loop stalls of at least one second include the blocked Python stack. SQLite work runs in a serialized worker; WAL checkpoints run separately every ten seconds. Context history writes are batched and unchanged items are skipped.

## Mobile installation and notifications

Mobile installation and push notifications require a browser-trusted HTTPS URL. Use a reverse proxy or Tailscale Serve:

```bash
sudo tailscale serve --bg --yes http://127.0.0.1:8765
```

Open the HTTPS URL on your phone. On Android, choose **Install app**; on iPhone, choose **Add to Home Screen** from Safari's share menu. Keep Tailscale connected when using a Tailscale URL.

Enable completion notifications in **Settings → General**, then send a test notification. On iPhone and iPad, iOS/iPadOS 16.4+ is required; launch Nexus from the home screen before enabling notifications. The server needs access to browser push services and supports `HTTPS_PROXY`.

**Settings → Features → Tool call ID** is off by default. Its value is captured when creating a conversation and retained across resume and reconnection. Enabled conversations label tool returns with sequential call IDs and provide `read_original` for archived evidence. Forks and side conversations inherit the IDs present at their context boundary and continue from the next number.

The model proxy supports native Responses WebSockets and sends incremental input with `previous_response_id`. Streaming HTTP Responses requests use a persistent upstream WebSocket per conversation and return SSE, preserving incremental upstream uploads after a client falls back to HTTP. Unavailable WebSockets fall back to HTTP for that request; subsequent requests try WebSocket again. Closed sockets reconnect with a full-input baseline, and idle HTTP-owned sockets close after five minutes. Client cancellation interrupts and drains the upstream response to preserve its continuation when supported. New and cold-loaded managed conversations defer agent-message preemption until the current model response finishes. History edits and context projections establish a fresh full-input baseline. HTTP fallback and native context-compaction requests retain incoming zstd encoding after rewriting. Request sizes persist in `<data-dir>/search.sqlite` (`upstream_requests`), attributed to machine, conversation, turn, model and request kind. Records contain transmitted body sizes before and after encoding, status, transport errors and elapsed time. `responses.websocket` measures actual JSON frames, including continuation IDs and incremental input. These sizes cover request bodies; transport framing and TLS overhead are additional.

```bash
uv run python scripts/request-traffic.py --data-dir .nexus --minutes 20
uv run python scripts/request-traffic.py --data-dir .nexus --thread THREAD_ID --by-turn --json
```

## Antigravity CLI

Install [Antigravity CLI](https://antigravity.google/docs/cli/) on a connected machine and run `agy login` as its execution user. Verify `agy login --status`, `agy models`, `agy usage --json` and `agy acp --help` in the same login shell. Nexus detects signed-in CLIs on connection and every five minutes. Reconnect the machine to discover a new installation immediately.

Choose **New session → Model → Antigravity (agy)**. Select a reasoning effort where available and choose Default, Accept edits or Plan. Existing sessions keep their backend. In **Account limits**, Google cards group machines by email and show each model group's remaining quota and reset times.

Nexus opens saved CLI conversations in tracked projects through [ACP](https://antigravity.google/docs/ide/extensions/acp/). Titles are searchable on discovery, message text after opening. Let an external CLI turn finish before continuing that conversation in Nexus. While Nexus runs a turn, additional messages queue in order. Stop cancels the active turn and clears the queue. Disconnecting the machine or restarting Nexus closes the ACP process. Saved history remains in agy. Names and archive flags set in Nexus apply inside Nexus.

Use the session menu or `/fork` for the latest completed turn, or fork from a specific assistant reply. Editing a prompt and retrying a reply start at the beginning of that turn. Nexus retains the session link, bot ID, model and earlier messages. The Antigravity CLI keeps the earlier version. Files stay as they are.

Open `/side` or `/btw` for a separate chat with inherited context. Use `/agents` for the parent and its saved subagents. Select a child to inspect its transcript or continue it after its current task finishes. Nexus can interrupt turns started through its ACP connection. A running external CLI task stays under the control of its original process.

`/usage` opens account limits. `/mcp` lists the Nexus tools provided to the session. The command picker includes commands advertised by agy, such as `/compact` and `/goal`. Attachments, group chats and Nexus MCP work with either backend.

## Everyday use

- Language: choose **English** or **简体中文** in **Settings → General → Language**. The choice is saved in this browser and takes effect immediately.
- Account limits: open **Account limits** at the bottom of the sidebar to view each OAuth account's five-hour and weekly quotas, reset times, and reset-credit count and expiration dates. Cards list associated machines; other authentication methods appear separately.
- Codex sessions: search, archive, edit history, fork, and regenerate. Each session and its new side chats default to its latest prefill model, retained across restarts. Messages sent during a run steer the active turn. Stop the current turn and background tasks separately.
- Codex agent trees: **More conversation settings** contains the subagent limit, **Reload runtime**, and execution permissions. Set the limit when creating a session or edit it later. Increases take effect immediately during active turns within the runtime ceiling (and reductions without existing subagents apply immediately too). Reductions with existing subagents retain the old capacity while they prepare handoff; the root confirms completion through `complete_agent_handoff`, or the owner selects **Complete handoff**. Use **Reload runtime** to explicitly refresh a session’s runtime (immediately when idle, or automatically once the tree becomes idle) so older sessions adopt the latest hooks, concurrency ceiling, and subagent settings proxy. Spawned subagents default to standard speed (`default`, non-fast) regardless of the root’s Fast setting. Use MCP `update_subagent_settings(reasoning_effort="high", service_tier="priority")` to change all currently running subagents in the tree, including nested agents. Supply any combination of `model`, `reasoning_effort` and `service_tier`. Each agent picks up its settings on the next model request. Use `list_agents` to inspect settings and `update_thread_settings` to change one agent. Interrupt stops the entire tree; Resume starts only the root. Side chats have independent controls.
- Side chats: use `/side question` or `/btw question` to start from the current context while the main session keeps running.
- Files and terminals: browse, edit, and download files; open interactive terminals from projects or sessions. Terminal output is recorded in full in `<data-dir>/terminals/`. Use the terminal header's history action to browse older output by page, then return to the live terminal. Recordings survive service restarts; deleting a terminal removes its recording.
- Group chats: add sessions to a group to coordinate agents. Explicit agent group sends appear in the group timeline.

See the [UI specification](ui-spec.md) for detailed interaction behavior.

## CLI, API, and MCP

```bash
uv run nexus machines
uv run nexus threads --machine MACHINE_ID
```

Clients connect to `http://127.0.0.1:8765` by default. Use `--url` or `NEXUS_URL` to select another server. The HTTP API is at `/api`; Streamable HTTP MCP is at `/mcp`.

Connecting an SSH machine automatically configures its `nexus` MCP server through a reverse tunnel to the control machine. The remote SSH server must allow remote TCP forwarding, and port `18765` must be available. Other MCP clients can use the service URL:

```toml
[mcp_servers.nexus]
url = "http://127.0.0.1:8765/mcp"
```

Agents can manage tasks with `list_machines` → `create_thread` → `send_message` → `wait_for_thread`, and send messages to six-character session IDs or groups. See the [API and protocol contract](api-contract.md) for endpoints, tools, and events.

For long tasks, call `wait_for_thread(machine_id, thread_id, turn_id=turn_id, notify=true)` once with the turn ID from `send_message`. On `subscribed`, continue other work or finish your turn. A Nexus message wakes an idle caller, steers active Codex or queues for active Antigravity. Use `read_history` for the result. Use `list_agents(running_only=true)` to see active agents.

## Demo scenes and screenshots

[demo.json](../src/nexus/demo.json) defines the built-in scene; [demo.py](../src/nexus/demo.py) loads it and handles interactive behavior. Copy the JSON to customize machines, projects, sessions, messages, and approvals:

```bash
uv run nexus serve --demo-config /tmp/scene.json --data-dir .nexus-demo --port 8766
```

Each thread has a unique `key`, `machineId`, `name`, and `cwd`. Turns have a `key` and native Codex `items`. Thread `age` sets last activity; turn `age` sets completion time, or start time for running turns, in seconds before startup. Optional thread `settings` configure the model, effort, and service tier (`priority` enables Fast). `tokenUsage` supplies shared usage, with per-thread overrides. An optional thread `goal` sets the objective, status, token budget, and usage shown above the composer. Requests reference thread and turn keys. Incoming agent messages use `origin.delivery.senderThread` to reference the sender's key.

[capture-demo.py](../scripts/capture-demo.py) starts the same demo runtime, captures the real UI, and stops the server. Install Chromium once with `uv run --extra dev playwright install chromium`, then provide a separate capture configuration:

```json
{
  "scene": "scene.json",
  "thread": "main",
  "output": "workspace.png",
  "language": "en",
  "theme": "light",
  "hideDemoLabel": true
}
```

```bash
uv run --extra dev python scripts/capture-demo.py /tmp/capture.json
```

Paths resolve relative to the capture configuration. Omit `scene` to use the built-in scene. Optional `viewport`, `deviceScaleFactor`, `panes` (`sidebar`, `session`), and `searchMode` control the view. Add `frame` with `padding`, `radius` (pixels), and `background` (CSS) to use the [window frame](../scripts/demo-frame.html). Scene and capture configurations can stay outside the repository.

## Development

```bash
uv sync --extra dev
uv run python scripts/check.py --build
```

Python uses Ruff with a 100-column line length and sorted imports. Run `uv run ruff check --fix .` and `uv run ruff format .` to apply the style.

Frontend source files keep clean unversioned paths. [assets.py](../src/nexus/assets.py) computes Merkle content hashes across the module graph at runtime, rewrites HTML, ES module, manifest, and Service Worker references automatically, serves matching `?v=` assets as `immutable`, and refreshes automatically when source files change.

After upgrading `openai-codex`, verify session creation, resume, steering, history editing, and approval replies with a real Codex runtime.

After changing Java in `src/nexus/android/`, rebuild the DEX with JDK 21 and Android SDK Platform 36 / Build Tools 36.0.0: `ANDROID_HOME=/path/to/sdk bash scripts/build-phone-numbers.sh`.

For API or protocol changes, deploy the backend before switching frontend assets, then verify page loading, requests, and reconnection in a real client. Verify clients with existing Service Worker caches after upgrading.
