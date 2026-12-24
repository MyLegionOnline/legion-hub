# Legion Hub v0.1.15

## Changes since v0.1.14

### Tasks

- **Agents propose separate tasks.** When an agent finds work that does not belong in the current conversation (a bug elsewhere, a refactoring, a follow-up feature), it can propose a separate task with the new `propose_task` tool instead of fixing it on the spot. The chat shows a card with the title, problem, context, acceptance criteria and, in a group room, the assignee: **Approve** creates and starts the task, **Revise** asks the agent for a new version of the card, **Reject** drops it. Nothing is created before you approve, and pending cards stay clickable after the conversation is closed. The approved spec and the conversation are attached to the task. The tool is offered in direct rooms whose agent runs on a model provider (the room's agent then reviews and merges the task) and in direct conversations with an agent in a group room that are not about an existing task (the task may go to another agent; ChatMaster reviews it). The task starts from the room's working branch and does not see the conversation's unmerged changes. A conversation can have at most 3 approved and 3 pending proposals. See [Tasks proposed by an agent](https://github.com/MyLegionOnline/legion-hub/blob/main/docs/CONFIGURATION.md#tasks-proposed-by-an-agent).
- **Each task works in its own git worktree.** New tasks now run in their own worktree under `.legion/wt/` in the room (introduced, switched off, in v0.1.11). Parallel tasks and a dialogue that writes files no longer switch the branch under each other; Gate 1 checks and merges in the task's tree, and the tree is removed once the task's branch is merged. Tasks started before the upgrade finish in the shared tree. If you hit a problem, set `ROOM_TASK_WORKTREES=0` in `.env` and restart the Hub to go back to the shared tree, and please report it.
- **Cancelling a task stops its agent.** When ChatMaster cancelled a task, or blocked another agent's task, only the status changed: the agent kept working next to the replacement task and could later move the cancelled task to review. The run is now stopped and its sessions are closed, as when you cancel on the board. Files the agent has already changed stay as they are.
- **File search finds what it should.** The agents' `grep` tool took patterns such as `a|b` or `\d+` literally and answered "No matches". `grep` and `find_file` now use ripgrep: such patterns work, and `.gitignore` is respected, so `node_modules` and other tasks' worktrees no longer fill the results. The workspace image also has `jq`.

### MCP servers

- **Access modes per server.** Each MCP server attached to a room now has an access mode, set next to "Available to" (**All MCP servers → Agents…**): **Ask** (the default, unchanged behaviour), **Confirm** (risky tools need an approval before they run; in a task, ChatMaster decides with the task's spec in front of it and hands the question to you when unsure) and **Trusted** (questions from the server are accepted automatically and recorded). A tool is risky unless the server marks it read-only. The approval card has **Allow**, **Allow All** (switches the server to Trusted in this room) and **Deny**. The VPS server and servers run from a local command keep their own policy.
- **MCP servers can ask questions mid-call.** The Hub now tells link, Market and image-based MCP servers that it can answer form questions (MCP elicitation), so a server that refused risky tools with "requires a client with form elicitation support" now asks instead. The question shows in the chat as a card with a form and **Accept** / **Decline**; unanswered questions expire after about five minutes. Every decision goes to the room history.
- **Edit a link MCP server in place.** The card of a server added by URL has an **Edit** button for its name, URL and authorization; rooms keep the server. Changing the URL of a server with provider sign-in, or switching to another authorization method, removes the old sign-in.

See [MCP server access modes](https://github.com/MyLegionOnline/legion-hub/blob/main/docs/CONFIGURATION.md#mcp-server-access-modes).

### Pipelines

- **Run a pipeline after another one.** A new trigger type, **After another pipeline** (Triggers tab), starts a pipeline when another pipeline of the same room finishes: by default when it succeeds, or on any of `succeeded`, `partial`, `failed`, `cancelled`. Filters and the input map read the finished run's report, each step's status (`run.nodes_by_key.repair.status`) and the steps' full outputs (`outputs.check.problems`), so the next pipeline knows which branch ran and what it returned. Every matching run starts its own run, limited to 20 an hour per trigger by default. Saving a trigger that would close a loop is refused, and a chain stops after four pipelines in a row. The source pipeline shows "Runs next", the started run links back to its source run, and ChatMaster can propose and list chain triggers. See [After another pipeline](https://github.com/MyLegionOnline/legion-hub/blob/main/docs/PIPELINES.md#after-another-pipeline).
- **Branches left by unfinished runs.** A cancelled, failed or rejected run keeps its branch, and the Branches window now shows the run's status next to it and offers to merge it into the working branch. The quick checks run on the merge result first; a conflict merges nothing. The branch of a run that is still going can no longer be deleted.
- **A run no longer stalls on a duplicate dependency.** When two skipped branches led back to the same earlier step, the next step could not be created and the run stopped moving forward.

## Install or upgrade

Upgrading from v0.1.14: run the install command again; it keeps `.env` and `config/legion.toml`, moves `LEGION_VERSION` to v0.1.15, pulls the images and restarts the Hub. If you upgrade by hand, set `LEGION_VERSION=v0.1.15` in `.env` and run `docker compose pull && docker compose up -d`.

Database: a new table `room_mcp_access` and a column `mcp_connection_snapshot.tool_annotations`, created when the Hub starts. Rooms keep the Ask mode until you change it. Link servers have their risky-tool hints only after their next check, so until then Confirm treats all their tools as risky.

Rooms that already have a workspace container get `jq` when that container is recreated.

What the Hub sends to Legion services did not change. The gateway calls MCP servers with protocol `2025-11-25` and the elicitation capability only for tool calls; tool discovery is unchanged.

## Known limitations

The limitations listed in the [v0.1.0 release notes](https://github.com/MyLegionOnline/legion-hub/blob/main/docs/RELEASE_NOTES_v0.1.0.md) still apply.
