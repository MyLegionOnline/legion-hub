# Legion Hub v0.1.13

## Changes since v0.1.12

### Pipelines

- **Conditional steps (`when`).** A pipeline step can carry a condition over the run input and the outputs of steps before it, such as `nodes.check.output.ok`, `not nodes.check.output.ok`, `nodes.check.output.status == "down"` or `count(nodes.article) == 0`. The condition has no `{{ }}`, compares one value with one JSON literal at most, and has no `and`/`or` or `<`/`>`. When it is false, the step is **not taken**: no task and no cost. Steps after it still run, as if it were not there, so two branches are two steps with opposite conditions, and a step that depends on both joins them again. Steps that were not taken do not make a run `partial`. The step whose output a condition reads becomes a dependency by itself; if it fails or is skipped, the conditional step is skipped. Conditions work on agent, approval and group steps and on steps inside a group, for each copy. The validator checks the field against the step's output schema, and warns when a prompt quotes a step that may not be taken (its value is then `null`). The Pipelines tab has a "Run only when" field on every step, shows the condition on the graph, and dims steps that were not taken in a run, its report and the task board. ChatMaster's pipeline-builder skill knows conditions, and its proposal card lists the conditional steps.
- **Pipeline documentation.** [docs/PIPELINES.md](https://github.com/MyLegionOnline/legion-hub/blob/main/docs/PIPELINES.md) describes templates, step types, references, conditions, runs and triggers.

### Branches

- **A task base that no longer exists.** When a goal branch is deleted, the tasks that were based on it fall back to the working branch instead of failing, and the Git panel marks such branches "base deleted". Deleting a goal branch also deletes the task branches already merged into it (each backed by a tag); the dialog lists which go along and which stay. A closed goal's branch is not created again.
- **Divergence follows git.** An open divergence is checked against git after every merge and branch deletion and, at most every 30 seconds, when the Git panel loads: a branch already merged by hand is resolved, a deleted branch is resolved, a merge that is now clean clears the state, and a review stuck for 10 minutes goes back to "detected". A merged branch no longer shows as diverged.
- **Divergence review for a goal.** A conflict between a goal branch and the working branch no longer stops at a bare `GIT_CONFLICT`: the goal gets the same review as a task (take the branch, rework it in a merge task, or delete it), from the Git panel or the chat card. ChatMaster no longer creates its own "resolve the conflict" tasks.
- **Checks on the merge result.** Before anything is merged into the working branch (a task at Gate 1, a goal, a direct merge, a branch taken from a review), the Hub builds the commit the merge would give, without moving a branch, and runs the room's declared checks on it in a throwaway worktree: the quick set for tasks, the full set for goals. If they fail, nothing is merged and the task or goal gets a divergence review that shows the failing checks. Rooms without declared checks, or with the CI provider set to none, merge as before; merge events say whether the checks passed, were not declared or were skipped.
- **Agents leave other branches alone.** During a task, an agent's shell command cannot move `main`, the working branch, goal branches or other tasks' branches: whatever it moved is put back (the moved commit is kept under `refs/legion/trash/`), the agent gets an error naming it, and the room gets an event. File tools in a task refuse to commit on the working branch.
- **Clean up merged branches.** The Git panel has "Clean up merged" next to "Show merged": it lists the branches already merged into their base or the working branch and deletes them after you confirm (each backed by a tag), skipping branches that are still in use — a live session, an unfinished task, an active goal, an open review, a running pipeline, a task worktree or a fresh branch. ChatMaster can show branch status, propose a cleanup and merge a branch, each after a card.
- **Repair branches.** For rooms tangled before these changes, "Repair branches" in the Branches header (or ChatMaster) clears goal records that point at deleted branches, reconciles every open divergence and runs the cleanup as a dry run, then posts one card: fixed, can be deleted, needs review. It deletes nothing from git by itself. `POST /rooms/{id}/git/repair` with `{"dry_run": true}` only reports.
- **Git panel.** The working branch starts expanded, so task branches are visible in a fresh room; the summary under the gates counts unmerged and diverged branches instead of always saying "Everything is merged". Pull, Push and the other repository actions moved into the repository card, with Push highlighted, and the former red "Publish to main" is now a quiet "Merge '<working branch>' to <release branch>" button at the bottom of the Branches card.

### Market Tools

- **Refusals the person resolves in Market.** When the Legion Gateway refuses a Tool call because the Legion Account has not accepted that Tool's Server Terms, or has not linked a Telegram chat for a Tool that sends to one, the agent is told what to do and on which Market page, and not to retry until it is done. Older Hubs show a generic Gateway error for the Telegram case.
- **Call context for Tools that serve several users.** A call to a Market Tool marked as serving several users at once (`tenant_aware`) now also carries the name of the room it comes from and, when the call is made by a step of a pipeline run, the pipeline's name. The Hub reads both itself, so an agent cannot put another name in their place; each is one line of at most 100 characters. Tools use them to label what they send (for example, the header of a notification). Tools that do not serve several users receive neither, as before.

## Install or upgrade

Upgrading from v0.1.12: run the install command again; it keeps `.env` and `config/legion.toml`, moves `LEGION_VERSION` to v0.1.13, pulls the images and restarts the Hub. If you upgrade by hand, set `LEGION_VERSION=v0.1.13` in `.env` and run `docker compose pull && docker compose up -d`.

Database: no changes (the "not taken" step status is kept in the run's existing state).

What the Hub sends to Legion services changed: with a call to a `tenant_aware` Market Tool, the room name and the pipeline name (see above) now reach the Legion Gateway and that Tool. What that Tool may do with them is set by its own Server Terms, which you accept in the Market before its first call.

## Known limitations

The limitations listed in the [v0.1.0 release notes](https://github.com/MyLegionOnline/legion-hub/blob/main/docs/RELEASE_NOTES_v0.1.0.md) still apply.
