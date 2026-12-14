# Legion Hub v0.1.14

## Changes since v0.1.13

### Tasks

- **Files written at the end of a session stay on the task branch.** When an agent repeated files in `close_session` that it had already written during the task, the copy was committed on the working branch instead of the task branch, and the task then diverged from the working branch with an "add/add" conflict on the same file. Close-time writes now go to the task's worktree, or to the task branch when the room has no task worktrees, and never to the working branch.

### MCP servers

- **Large tool catalogs.** A server that lists many tools no longer fails the check with "invalid response". The Hub and the Gateway now accept up to 512 tools and 1 MiB of tool metadata; a tool description longer than 4096 bytes is cut instead of rejecting the server. When a server is still refused, the card says why, with the measured value and the limit (for example, "lists 600 tools; the Hub accepts at most 512"), and names the tool when one tool is the problem. New refusal codes: `mcp_too_many_tools`, `mcp_tools_too_large`.
- **Agents can run "Check again".** During a task an agent can re-check the room's MCP servers in its scope with the `mcp_recheck` tool (at most once every 30 seconds per server); tools that appear are available in the same session. Before a task is parked as blocked on a server that failed, the Hub re-checks that server once. A check stuck in "checking" for more than 60 seconds no longer blocks automatic checks, and an OAuth-linked server whose token was rejected during the check refreshes the token once and tries again. Direct dialogue sessions do not have the tool yet.
- **Environment variables of a personal MCP server.** Settings → Secrets has an "MCP environment variable" type, and the import form binds each variable the server declares to such a Secret (an existing one, or a new one saved in place). Before, the list of Secrets to bind was always empty. Declare the variables in `env` with empty values; existing bindings are kept when the server is updated.

## Install or upgrade

Upgrading from v0.1.13: run the install command again; it keeps `.env` and `config/legion.toml`, moves `LEGION_VERSION` to v0.1.14, pulls the images and restarts the Hub. If you upgrade by hand, set `LEGION_VERSION=v0.1.14` in `.env` and run `docker compose pull && docker compose up -d`.

Database: no changes.

What the Hub sends to Legion services did not change.

## Known limitations

The limitations listed in the [v0.1.0 release notes](https://github.com/MyLegionOnline/legion-hub/blob/main/docs/RELEASE_NOTES_v0.1.0.md) still apply.
