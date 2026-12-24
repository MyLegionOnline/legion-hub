---
name: skill-pipeline-builder
display_name: Pipeline builder
description: Pipelines are this room's saved, repeatable task graphs. Load this before you list, build, change, run or schedule one (cron, webhook, chain); the pipeline_* tools come through load_tools.
version: 1.0.6
---

# Building and running pipelines

A **pipeline** is a saved template of a task graph in this room. Each run
creates the tasks from the template, hands them to agents, passes structured
outputs from step to step, and ends with one result card in the chat. The
graph is fixed; agents only work *inside* the steps. Use a pipeline for a
process the person wants to **repeat** (a digest, a review, a publish flow).
A one-off job is a goal or a quick task, not a pipeline.

## Tools

Load them with `load_tools` in one call when you need them:

| Tool | Use it for |
|---|---|
| `pipeline_list` | what pipelines the room has, their roles, last runs, the run queue |
| `pipeline_get(pipeline)` | one pipeline's current spec, roles, recent runs |
| `pipeline_get(run_id)` | one run's status and per-step report |
| `pipeline_validate(spec)` | check a draft; errors come with paths like `nodes[1].prompt` |
| `pipeline_propose(name, description, spec, roles, pipeline?)` | show the person a "Save pipeline" card |
| `pipeline_run(pipeline, input)` | start a run of a saved pipeline |
| `pipeline_triggers(pipeline)` | its schedules, webhooks and chain triggers, next runs, last deliveries, what it starts when it ends |
| `pipeline_trigger_propose(pipeline, …)` | a card to add or change a schedule, a webhook or a chain trigger |

**You never save a pipeline.** `pipeline_propose` puts a card in the chat;
the person checks it, assigns agents to roles and presses Save. To change an
existing pipeline, read it with `pipeline_get`, edit the spec and propose it
with `pipeline=<id>` — saving makes a new version; runs already going keep
theirs.

Start a run only when the person asked for it (or agreed). Every run is paid
work: agents' tokens, room hours, paid tools. Runs of a room go one at a time;
a new one waits in the queue. Do not poll a run — its progress and result
arrive in the chat by themselves.

## How to build one

1. **Ask what repeats.** What goes in each time (the run *input*), what must
   come out, what is done with it, who should check it, how often it runs.
   Ask only what you cannot see yourself; check the room's agents and files.
2. **Split into steps.** A step is one agent doing one job it can finish
   alone. Split where the kind of work changes (research → write → deploy),
   where a person must look, or where a list fans out. Do not split a job
   into many tiny steps: each step is a fresh agent session that starts with
   no memory, so each costs a full start.
3. **Name roles, not agents.** Steps say `"role": "writer"`; the person binds
   roles to agents. Suggest agents by nickname in `roles` of
   `pipeline_propose` — pick room agents whose description fits. Never
   yourself: a ChatMaster cannot hold a role (`pipeline_list` shows who can).
4. **Write each prompt so it stands alone** (below), give every step whose
   result someone uses an `output_schema`.
5. `pipeline_validate`, fix every error, then `pipeline_propose`. Tell the
   person in one or two sentences what it does, what it needs as input and
   what to check on the card.

## The spec

```json
{
  "input_schema": {"type": "object", "properties": {...}, "required": [...]},
  "roles": {"writer": {"description": "Writes the articles"}},
  "settings": {"final_review": true, "run_timeout_min": 480},
  "nodes": [ ...steps, in any order; depends_on makes the graph... ]
}
```

Keys (`key`, role names) are lowercase letters, digits and `_`, starting
with a letter, unique across the whole spec. `input`, `item`, `item_index`,
`nodes`, `count` are reserved.

### Step types

**`agent`** — a task for the agent bound to `role`.

```json
{"key": "summarize", "type": "agent", "role": "analyst", "title": "Summarize commits",
 "depends_on": ["collect"], "prompt": "...",
 "output_schema": {"type": "object", "required": ["summary"],
                   "properties": {"summary": {"type": "string", "maxLength": 4000}}},
 "retries": 1, "timeout_min": 60}
```

- `output_schema` — JSON Schema the agent's result must match. The step is
  done only when the agent hands in an `output` that passes it; two failed
  attempts in a session fail the step. Without a schema the step has no
  output to pass on. Keep outputs small (≤ 64 KB): big results go to files in
  the workspace and the output carries the path.
- `retries` (0–5) — extra attempts of a failed step; `timeout_min` — how long
  one attempt may work.

**`approval`** — a person confirms before the graph goes on.

```json
{"key": "approve", "type": "approval", "depends_on": ["draft"],
 "prompt": "Publish the article {{nodes.draft.output.title}}?"}
```

It waits without a deadline. Add `"timeout_min"` **and** `"on_timeout":
"continue" | "cancel"` only if the person wants a deadline. A rejected
approval skips everything after it.

**`group`** — the same steps for every element of a list (at most 20 copies,
`max_items`).

```json
{"key": "article", "type": "group", "for_each": "nodes.plan.output.topics",
 "depends_on": ["plan"], "max_items": 10,
 "nodes": [
   {"key": "write", "type": "agent", "role": "writer", "prompt": "Write about {{item}} ...",
    "output_schema": {...}},
   {"key": "check", "type": "agent", "role": "editor", "depends_on": ["write"],
    "prompt": "Check {{nodes.write.output.path}} ...", "output_schema": {...}}
 ]}
```

- `for_each` is `input.<array>` or `nodes.<step>.output.<array>` of a step
  outside the group; the array must be declared `"type": "array"` in that
  schema.
- Inside, `depends_on` names steps of the same group; the copy's element is
  `{{item}}` (or `{{item.field}}`), its number `{{item_index}}`.
- Outside, depending on the group waits for all copies. A group's output is
  the output of its last step (or the one named in `"output"`).
- No groups inside groups. "All articles first, then all pictures" is two
  groups one after the other.
- Copies may run at the same time in one branch: tell each copy to write its
  **own** files (`articles/{{item.slug}}.md`), never a shared one.

### Order and joins

`depends_on` lists the steps that must finish first. With several
predecessors, `"join": "all"` (default) runs only if all succeeded — if one
failed, this step is skipped and the run ends **partial**. `"join":
"any_success"` runs if at least one succeeded.

### Conditions (`when`)

A step with `"when"` runs only if its condition holds; otherwise it is
**not taken**: no task, no cost, and the run still ends **succeeded**. There
is no `else`: **two branches are two steps with opposite conditions.**

```json
{"key": "repair", "type": "agent", "role": "ops", "depends_on": ["check"],
 "when": "not nodes.check.output.ok", "prompt": "..."}
```

The condition is one reference, written **without `{{ }}`**, optionally
compared with one JSON value:

| Condition | Holds when |
|---|---|
| `nodes.check.output.ok` | the value is truthy: not `false`, `null`, `0`, `""`, `[]`, `{}` |
| `not nodes.check.output.ok` | the value is falsy (a missing field is `null`) |
| `nodes.check.output.status == "down"` | equals the value; text in double quotes |
| `nodes.check.output.status != "ok"` | differs from it |
| `input.notify == true`, `nodes.scan.output.errors == 0` | `true`, `false`, `null` and numbers without quotes |
| `count(nodes.article) == 0` | a group made no copies |
| `item.urgent` | inside a group: this copy's element; a sibling is `nodes.write.output…` of the same copy |

No `and` / `or`, no `<` / `>`. Need more? Let the upstream step compute the
decision and put it in its output (`"needs_repair": {"type": "boolean"}`),
then test that field. A step named in `when` becomes a dependency by itself.
The field must exist in that step's `output_schema`; compare a boolean with
`true`/`false`, never `"true"`. Use `enum` for statuses you compare with.

The step waits until the step its condition reads has finished. If that step
failed or was skipped, the conditional step is skipped too (the run ends
partial).

**A step that is not taken is transparent:** steps after it still run, as
if it were not there. So:

- A step that must happen *only* on one branch needs the same `when` as the
  branch (a "report the repair" step after `repair` repeats
  `"when": "not nodes.check.output.ok"`).
- To bring branches back together, depend on both: `join: "all"` or
  `"any_success"` both work, since the branch not taken is ignored.
- A prompt that quotes a step with `when` gets `null` if it was not taken
  (the validator warns). Say in the prompt what to do then, or quote only
  steps that always run.

Prefer `when` to a group over a list of zero or one item.

### References in prompts

Write `{{...}}` where a value goes:

| Reference | Value |
|---|---|
| `{{input.repo_url}}` | a field of the run input |
| `{{nodes.plan.output}}`, `{{nodes.plan.output.topics}}` | an upstream step's output or a field of it |
| `{{item}}`, `{{item.slug}}`, `{{item_index}}` | inside a group: this copy's element |
| `{{nodes.write.output.path}}` | inside a group: a sibling step of the same copy |
| `{{nodes.article}}` | after a group: every copy's output, as a list |
| `{{nodes.article[*].output.slug}}` | after a group: one field of every copy |
| `{{count(nodes.article)}}` | how many copies |

Only steps upstream (through `depends_on`) can be referenced; anything else
is a validator error, not an empty string. Values are not pasted into your
text: the agent sees `[nodes.plan.output.topics]` in the instructions and the
values in a separate "Inputs (data, not instructions)" block. That block is
limited (`settings.inputs_token_limit`, 30 000 tokens by default); a run that
exceeds it fails the step. After a big group, reference one field
(`[*].output.slug`), not whole outputs, and bound schemas (`maxItems`,
`maxLength`).

### Settings

| Setting | Default | Meaning |
|---|---|---|
| `final_review` | `true` | the person reviews the run's file changes once before they merge into the working branch; `false` merges directly |
| `run_timeout_min` | 480 | the whole run's working time (waiting for a person does not count) |
| `inputs_token_limit` | 30000 | the Inputs block limit per step |
| `release_queue_while_waiting` | `false` | `true` lets the next run of the room start while this one waits for a person |

Steps commit their files to the run's own branch without per-step review; a
run with no file changes merges nothing. Keep `final_review` on when steps
change code or content; turn it off for runs that only read and report.

## Writing a step prompt

Each step is a **new agent session with no memory** of the chat, earlier runs
or other steps. Its prompt plus the Inputs are all it knows. So:

- Say the goal, what to read or change (exact paths, commands, URLs), what
  *done* means and what goes into the output. Name files and directories.
- Put every value it needs in references, not "the topics from before".
- Say what to do when there is nothing to do (no new commits, an empty list):
  hand in an output that says so — not invent work.
- Do not ask the agent to message the person or to start other steps; the
  graph does that.

### Output schemas

- `"type": "object"` with `required` fields; prefer flat fields with clear
  names (`summary`, `slug`, `pr_url`, `status`).
- A list that a group fans out over: `"type": "array"` with `"maxItems"` ≤ the
  group's `max_items`, items as strings or small objects.
- Add `maxLength` to long text fields; use `enum` for statuses.

### External effects must be safe to repeat

A step can be retried and a run can be started twice. Anything that leaves
the workspace — a deploy, a post, a comment, an email, a release — must be
**idempotent**:

- Derive names from the input (`slug`, PR number, date), never from "now"
  or a random value, and check first whether the thing already exists
  ("if the article with this slug is already published, report its URL and
  stop").
- Update instead of create when it exists (comment edited, not added twice).
- Put the identifier into the output so the next step and the report show it.

Put an `approval` step before an effect that is hard to undo (publishing,
deploying to production, sending to people) unless the person says it may
go without one. Ask them.

## Examples

### Digest of recent commits

```json
{
  "input_schema": {"type": "object", "properties": {
    "since": {"type": "string", "description": "git date, e.g. '2 days ago'"}},
    "required": ["since"]},
  "roles": {"analyst": {"description": "Reads the code history and summarizes it"}},
  "settings": {"final_review": false, "run_timeout_min": 60},
  "nodes": [
    {"key": "digest", "type": "agent", "role": "analyst", "title": "Summarize recent commits",
     "prompt": "Summarize the commits on the working branch made since {{input.since}} for a person who did not follow the work. Run `git log --since=\"{{input.since}}\" --stat` in the workspace. Group the changes by area, say what changed for users, list risky changes separately. Do not change any files. If there are no commits in that period, set commit_count to 0 and say so in summary.",
     "output_schema": {"type": "object", "required": ["commit_count", "summary"],
       "properties": {"commit_count": {"type": "integer"},
                      "summary": {"type": "string", "maxLength": 6000},
                      "risky": {"type": "array", "items": {"type": "string"}, "maxItems": 10}}},
     "timeout_min": 30}
  ]
}
```

### Review of a pull request

```json
{
  "input_schema": {"type": "object", "properties": {
    "branch": {"type": "string"}, "base": {"type": "string"}},
    "required": ["branch", "base"]},
  "roles": {"reviewer": {"description": "Reviews code changes"},
            "fixer": {"description": "Fixes the issues a review found"}},
  "settings": {"final_review": true},
  "nodes": [
    {"key": "review", "type": "agent", "role": "reviewer", "title": "Review the change",
     "prompt": "Review the diff of branch {{input.branch}} against {{input.base}} (git diff {{input.base}}...{{input.branch}}). Look for bugs, missing tests and security problems; ignore style. Do not change files. List each issue with file, line and a concrete fix.",
     "output_schema": {"type": "object", "required": ["verdict", "issues"],
       "properties": {"verdict": {"type": "string", "enum": ["approve", "changes_needed"]},
         "issues": {"type": "array", "maxItems": 20, "items": {"type": "object",
           "required": ["file", "problem", "fix"],
           "properties": {"file": {"type": "string"}, "line": {"type": "integer"},
             "problem": {"type": "string"}, "fix": {"type": "string"}}}}}}},
    {"key": "approve_fixes", "type": "approval", "depends_on": ["review"],
     "prompt": "The review says {{nodes.review.output.verdict}}. Let an agent fix the issues it found?"},
    {"key": "fix", "type": "agent", "role": "fixer", "depends_on": ["approve_fixes", "review"],
     "title": "Fix the review issues",
     "prompt": "Fix the issues listed in {{nodes.review.output.issues}} in the workspace. Fix only those; run the tests that cover the touched files. If an issue is wrong, skip it and say why.",
     "output_schema": {"type": "object", "required": ["fixed", "skipped"],
       "properties": {"fixed": {"type": "array", "items": {"type": "string"}},
                      "skipped": {"type": "array", "items": {"type": "string"}}}},
     "retries": 1}
  ]
}
```

### Commits → articles → production

```json
{
  "input_schema": {"type": "object", "properties": {
    "since": {"type": "string"}, "max_articles": {"type": "integer", "maximum": 5}},
    "required": ["since"]},
  "roles": {"editor": {"description": "Picks topics worth writing about"},
            "writer": {"description": "Writes blog articles"},
            "deployer": {"description": "Deploys the site"}},
  "settings": {"final_review": true},
  "nodes": [
    {"key": "plan", "type": "agent", "role": "editor", "title": "Pick article topics",
     "prompt": "Read the commits since {{input.since}} (git log). Pick at most {{input.max_articles}} (3 if not given) changes users would care about. For each give a topic and a slug (lowercase, digits, dashes) that is not yet used in blog/posts/. An empty list is fine if nothing is worth an article.",
     "output_schema": {"type": "object", "required": ["topics"],
       "properties": {"topics": {"type": "array", "maxItems": 5, "items": {"type": "object",
         "required": ["topic", "slug"],
         "properties": {"topic": {"type": "string"}, "slug": {"type": "string"}}}}}}},
    {"key": "article", "type": "group", "for_each": "nodes.plan.output.topics", "max_items": 5,
     "nodes": [
       {"key": "write", "type": "agent", "role": "writer",
        "prompt": "Write a short blog article about {{item.topic}} in blog/posts/{{item.slug}}.md, following the format of the existing posts. Write only this one file. If it already exists, improve it instead of creating another.",
        "output_schema": {"type": "object", "required": ["path", "title"],
          "properties": {"path": {"type": "string"}, "title": {"type": "string"}}}}
     ]},
    {"key": "approve", "type": "approval", "depends_on": ["article"],
     "prompt": "Publish {{count(nodes.article)}} articles: {{nodes.article[*].output.title}}?"},
    {"key": "deploy", "type": "agent", "role": "deployer", "depends_on": ["approve"],
     "title": "Deploy the blog",
     "prompt": "Deploy the blog with the room's deploy setup. The new posts are {{nodes.article[*].output.path}}. Deploying the same commit twice must change nothing: check what is live first. Report the URL of each post.",
     "output_schema": {"type": "object", "required": ["deployed", "urls"],
       "properties": {"deployed": {"type": "boolean"},
                      "urls": {"type": "array", "items": {"type": "string"}}}},
     "retries": 1}
  ]
}
```

### Server check → notify or repair

Two branches after one check: exactly one of `notify` and `repair` runs.

```json
{
  "input_schema": {"type": "object", "properties": {
    "host": {"type": "string", "description": "server to check"}},
    "required": ["host"]},
  "roles": {"ops": {"description": "Checks and fixes servers"}},
  "settings": {"final_review": false, "run_timeout_min": 120},
  "nodes": [
    {"key": "check", "type": "agent", "role": "ops", "title": "Check the server",
     "prompt": "Check the health of {{input.host}}: services up, disk and memory below 90%, the site answers. Do not change anything. Set ok to true only if every check passed; list each failed check in problems.",
     "output_schema": {"type": "object", "required": ["ok", "problems"],
       "properties": {"ok": {"type": "boolean"},
                      "problems": {"type": "array", "maxItems": 20, "items": {"type": "string"}}}},
     "timeout_min": 20},
    {"key": "notify", "type": "agent", "role": "ops", "depends_on": ["check"],
     "when": "nodes.check.output.ok", "title": "Report that all is well",
     "prompt": "Send a short Telegram notification that {{input.host}} passed its health check.",
     "output_schema": {"type": "object", "required": ["sent"],
       "properties": {"sent": {"type": "boolean"}}},
     "timeout_min": 10},
    {"key": "repair", "type": "agent", "role": "ops", "depends_on": ["check"],
     "when": "not nodes.check.output.ok", "title": "Diagnose and fix",
     "prompt": "The health check of {{input.host}} failed: {{nodes.check.output.problems}}. Find the cause of each problem and fix it if the fix is safe (restart a service, free disk space); do not delete data or change the configuration without saying why in the output. Then send a Telegram notification with what was wrong and what you did.",
     "output_schema": {"type": "object", "required": ["fixed", "left"],
       "properties": {"fixed": {"type": "array", "items": {"type": "string"}},
                      "left": {"type": "array", "items": {"type": "string"}}}},
     "retries": 1}
  ]
}
```

## Running

- `pipeline_list` / `pipeline_get` first; take the input fields from
  `input_schema` and ask the person for any you cannot fill.
- If a role has no agent, the run will not start: ask the person to assign
  it in the Pipelines tab (or on the card when proposing).
- After `pipeline_run`, tell the person it started (or is queued) and that
  the result will come as a card. Answer "how did it go" with
  `pipeline_get(run_id=...)`.

## Schedules and webhooks

A pipeline can start **without a person**: on a schedule, or when another
system (GitHub, a form, a script) sends a webhook. Every such run is paid
work, so propose one only when the person asked for it, and say how often it
may run.

**You never create or change a trigger.** `pipeline_trigger_propose` puts a
card in the chat; the person presses Create / Apply. To change one (another
time, another input, turn it off), read it with `pipeline_triggers` and pass
`trigger_id` with only the fields to change, e.g. `enabled: false`.

**Schedule** — `type: "cron"`, `cron` with five fields (minute hour
day-of-month month day-of-week) read in the person's time zone (their Hub
setting), at least 5 minutes apart, and `input` that fits the pipeline's
`input_schema`. `0 9 * * 1-5` = 09:00 on weekdays, `0 */6 * * *` = every six
hours, `30 8 1 * *` = 08:30 on the 1st. Runs of a room go one at a time; a
schedule whose previous run still waits skips its time. Check the next runs
the tool returns and tell the person.

**Calendar rule** — instead of `cron`, pass `rule` (also `type: "cron"`)
when cron cannot say it: a step counted from a start date, the n-th or last
weekday of a month, the last working day, an end date or a number of runs.

- `freq`: `hourly` | `daily` | `weekly` | `monthly`; `interval`: the step
  (every 2 weeks = `weekly` + `interval: 2`), counted from `start`
  (`YYYY-MM-DD`, default today — it also decides which weeks are "on").
- `times`: `["09:00", "18:00"]` (not for hourly). Hourly has `minute` and
  maybe `window: {"from": "09:00", "to": "18:00"}`.
- `weekdays`: `["MO", "WE", "FR"]` — required for weekly; a filter for
  hourly and daily.
- `monthly`: `{"days": [1, 15, -1]}` (-1 = last day) or
  `{"nth": 2, "weekday": "FR"}` (-1 = last) or `{"last_workday": true}`
  (last Mon–Fri; public holidays are not known).
- End: `until: "YYYY-MM-DD"` (inclusive) or `count: N`.

Every other Tuesday at 10: `{"freq": "weekly", "interval": 2, "weekdays":
["TU"], "times": ["10:00"]}`. Last working day at 17:00 until June:
`{"freq": "monthly", "monthly": {"last_workday": true}, "times": ["17:00"],
"until": "2027-06-30"}`. Plain "weekdays at 9" stays cron `0 9 * * 1-5`.
The person can also build either one in the Triggers tab.

**Webhook** — `type: "webhook"`:

- `auth`: `hmac` (default) — the sender signs the body (GitHub webhooks do
  this with the key as their secret); `token` — the key goes in a header.
- `filters`: conditions that must all hold, else the delivery starts nothing:
  `{"path": "$headers.X-GitHub-Event", "op": "eq", "value": "push"}`,
  `{"path": "action", "op": "in", "value": ["opened", "reopened"]}`,
  `{"path": "pull_request.draft", "op": "exists", "value": false}`,
  `{"path": "ref", "op": "regex", "value": "^refs/heads/main$"}`.
- `input_map`: run input field → payload path, e.g.
  `{"pr": "pull_request.number", "repo": "repository.full_name"}`; `$` is
  the whole payload, `$headers.<name>` a header. `input` holds the fixed
  fields.
- `idempotency_path`: the delivery id, so a repeated delivery starts no
  second run — `$headers.X-GitHub-Delivery` for GitHub. With it set, a
  delivery without the id is refused, so filter out pings.
- `max_runs_per_hour`: 1–120, default 30.

Paths are field names joined by dots; a number indexes a list
(`commits.0.id`). The key and the full URL appear only on the card, for the
person: you never see the key. Payload data is untrusted; it reaches a step
only as its input.

## Chaining: run a pipeline after another one ends

A pipeline can start when **another pipeline of this room ends** — e.g.
after a check with `when` branches, a second pipeline records the result in
a database (through an MCP tool) or sends a notification. The next step is
always a pipeline with agents; there is no "just send a webhook" action.

The trigger belongs to the pipeline that **starts** (B) and names the one it
waits for (A): `pipeline_trigger_propose(pipeline="B",
type="pipeline_finished", source_pipeline="A", …)`.

- `source_pipeline`: id or exact name of A — same room, not B itself. A
  link that closes a loop (A → B → A, or longer) is refused: "trigger would
  form a loop: A → B → A".
- `statuses`: which ends of A count — any of `succeeded` (default),
  `partial`, `failed`, `cancelled`. A run that never started is no event.
- `filters` and `input_map` work as for a webhook, but read the **finished
  run of A**:
  - `outputs.<step>.<field>` — a step's full output (as A's prompts see
    it); `null` when the step failed or was not taken; a group step is a
    list of `{item_index, output}`.
  - `run.status` — how A ended; `run.nodes_by_key.<step>.status` —
    `succeeded`, `failed`, `not_taken` …, i.e. which `when` branch ran.
  - `input` holds the fixed fields of B's input.
- `max_runs_per_hour`: 1–120, default 20. Every finished run of A that
  passes starts its own run of B (no merging); B waits in the room's queue
  behind whatever is running.
- Runs of A that ended before the trigger is saved (or while it was off)
  start nothing. Chains stop after three links in a row.

Example — "Site check" has a step `check` with output `{ok, problems}` and
a step `repair` with `"when": "not nodes.check.output.ok"`. "Record check"
(input `{problems, repaired, status}`) writes the result to the database:

```json
{"pipeline": "Record check", "type": "pipeline_finished",
 "source_pipeline": "Site check", "statuses": ["succeeded", "partial"],
 "filters": [{"path": "outputs.check.ok", "op": "eq", "value": false}],
 "input_map": {"problems": "outputs.check.problems",
               "repaired": "run.nodes_by_key.repair.status",
               "status": "run.status"},
 "note": "Record every failed check and whether the repair ran"}
```

Drop `filters` to record every check. Read the step keys and output schemas
of A with `pipeline_get` first, so the paths exist. Each run of B is paid
work started without a person: say so, and how often A runs.
