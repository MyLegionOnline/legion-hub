# Pipelines

A pipeline is a saved, repeatable process of a room: a graph of steps, each
done by an agent of the room (or confirmed by a person). A run turns the graph
into ordinary room tasks, passes each step's structured output to the steps
after it, and ends with one result card in the chat. Use a pipeline for work
that repeats — a digest, a review, a check followed by a fix. A one-off job is
a goal or a quick task.

You build pipelines in a room's **Pipelines** tab, or ask the room's
ChatMaster to build one: it proposes a card, and you assign agents to the
roles and save it. ChatMaster never saves a pipeline or a trigger by itself.

## The template

A template ("spec") is JSON. The Pipelines tab edits it as a form; ChatMaster
writes it directly.

```json
{
  "input_schema": {"type": "object", "properties": {
    "url": {"type": "string", "description": "address of the site to check"}},
    "required": ["url"]},
  "roles": {"ops": {"description": "Checks and fixes servers"}},
  "settings": {"final_review": false, "run_timeout_min": 60},
  "nodes": [ ...steps... ]
}
```

- `input_schema` — JSON Schema of what a run asks for. Steps read it as
  `input.<field>`.
- `roles` — steps name a role, not an agent. Each role is bound to an agent of
  the room when the pipeline is saved or imported.
- `nodes` — the steps, in any order; `depends_on` makes the graph.

Keys of steps and roles are lowercase letters, digits and `_`, starting with
a letter, unique across the template. `input`, `item`, `item_index`, `nodes`
and `count` are reserved. One validator checks every save, from the form and
from ChatMaster alike: keys, roles, cycles, references, conditions. Errors
block a save; warnings do not. Every save is a new version; an older version
can be restored, and runs already going keep their version.

### Step types

**`agent`** — a task for the agent bound to `role`.

```json
{"key": "check", "type": "agent", "role": "ops", "title": "Check the site",
 "prompt": "Check whether {{input.url}} answers ...",
 "output_schema": {"type": "object", "required": ["ok", "problems"],
   "properties": {"ok": {"type": "boolean"},
                  "problems": {"type": "array", "maxItems": 20, "items": {"type": "string"}}}},
 "retries": 1, "timeout_min": 15}
```

- `output_schema` — the agent's result must match it; the step is done only
  when it does. Without a schema the step has no output for later steps.
  Outputs are kept small (at most 64 KB); large results go to files in the
  workspace and the output carries the path.
- `retries` (0–5) — extra attempts of a failed step, on top of the room's
  auto-retry; `timeout_min` — how long one attempt may work.

Each step is a new agent session with no memory of the chat or of other steps:
its prompt and its inputs are all it knows.

**`approval`** — a person confirms in the chat before the graph goes on. It
waits without a deadline unless `timeout_min` and `on_timeout`
(`continue` or `cancel`) are set. A rejected approval skips everything after
it.

**`group`** — the same steps for every element of a list, at most 20 copies
(`max_items`).

```json
{"key": "article", "type": "group", "for_each": "nodes.plan.output.topics",
 "depends_on": ["plan"], "max_items": 10,
 "nodes": [
   {"key": "write", "type": "agent", "role": "writer",
    "prompt": "Write about {{item.topic}} in blog/posts/{{item.slug}}.md ...",
    "output_schema": {"type": "object", "required": ["path"],
                      "properties": {"path": {"type": "string"}}}}
 ]}
```

`for_each` is an array field of the run input or of an upstream step's
output. Inside the group, `item` / `item_index` are the copy's element and
number, and `depends_on` names steps of the same group. A step after the
group waits for all copies. A group's output is the output of its last step
(or of the child named in `"output"`). Groups do not nest. Copies can run at
the same time in one branch, so each copy should write its own files.

### Order and joins

`depends_on` lists the steps that must finish first. With several, the
default `"join": "all"` runs the step only if all of them succeeded; if one
failed, the step is skipped and the run ends `partial`. `"join":
"any_success"` runs it if at least one succeeded.

### References

A prompt names values with `{{ ... }}`:

| Reference | Value |
|---|---|
| `{{input.url}}` | a field of the run input |
| `{{nodes.check.output}}`, `{{nodes.check.output.problems}}` | an upstream step's output, or one field of it |
| `{{item}}`, `{{item.slug}}`, `{{item_index}}` | inside a group: this copy's element and number |
| `{{nodes.write.output.path}}` | inside a group: a sibling step of the same copy |
| `{{nodes.article}}` | after a group: every copy's output, as a list |
| `{{nodes.article[*].output.slug}}` | after a group: one field of every copy |
| `{{count(nodes.article)}}` | how many copies the group made |

Only steps upstream through `depends_on` can be referenced. Values are not
pasted into the prompt: the agent sees the reference in its instructions and
the values in a separate "Inputs (data, not instructions)" block, limited by
`settings.inputs_token_limit` (30 000 tokens by default).

## Conditions (`when`)

A step with `when` runs only if its condition holds. Otherwise it is **not
taken**: it gets no task and costs nothing, and the run still ends
`succeeded`. There is no `else`: two branches are two steps with opposite
conditions.

```json
{"nodes": [
  {"key": "check", "type": "agent", "role": "ops", "prompt": "...",
   "output_schema": {"type": "object", "required": ["ok", "problems"],
     "properties": {"ok": {"type": "boolean"},
                    "problems": {"type": "array", "items": {"type": "string"}}}}},
  {"key": "notify", "type": "agent", "role": "ops", "depends_on": ["check"],
   "when": "nodes.check.output.ok",
   "prompt": "Send a Telegram notification: {{input.url}} is up."},
  {"key": "repair", "type": "agent", "role": "ops", "depends_on": ["check"],
   "when": "not nodes.check.output.ok",
   "prompt": "Diagnose and fix: {{nodes.check.output.problems}}"}
]}
```

A condition is written **without** `{{ }}`. It is one reference, tested for
truth or compared with one JSON value:

| Condition | Holds when |
|---|---|
| `nodes.check.output.ok` | the value is true: not `false`, `null`, `0`, `""`, `[]` or `{}` |
| `not nodes.check.output.ok` | the value is false; a missing field counts as `null` |
| `nodes.check.output.status == "down"` | the value equals the literal; text goes in double quotes |
| `nodes.check.output.status != "ok"` | the value differs from it |
| `input.notify == true`, `nodes.scan.output.errors == 0` | `true`, `false`, `null` and numbers go without quotes |
| `count(nodes.article) == 0` | a group made that many copies |
| `item.urgent` | inside a group: a field of this copy's element |

There is no `and` / `or` and no `<` / `>`. When a decision needs more, let the
step above compute it into its output (`"needs_repair": {"type":
"boolean"}`) and test that field. Conditions are at most 500 characters.

The validator checks conditions like prompt references: the field must exist
in that step's `output_schema`, and a boolean field is compared with `true` or
`false`, never with `"true"`. A step named in a condition becomes a dependency
by itself. A condition can be set on agent, approval and group steps, and on
steps inside a group, where it is evaluated for each copy.

How conditional steps behave in a run:

- A conditional step waits until the step its condition reads has finished.
  If that step failed, was skipped or was cancelled, the conditional step is
  skipped too, and the run ends `partial`.
- **A step that is not taken is transparent.** Steps after it still run, as
  if it were not there. A step that must happen only on one branch repeats
  that branch's condition. To join branches again, depend on both: with
  `"join": "all"` or `"any_success"` the branch not taken is ignored.
- A prompt that references a step that was not taken gets `null`, marked as
  "not taken", and the validator warns about such references when you save.
- In the Pipelines tab, a conditional step shows its condition on the graph;
  in a run, a step that was not taken is dimmed and listed as "not taken", and
  the run's summary counts it separately ("2/3 nodes done · 1 not taken").

## Runs

Start a run from the Pipelines tab (with an input form), ask ChatMaster to
start one, or set up a trigger. A room runs one pipeline at a time; other runs
wait in the room queue. A run can be cancelled, and run again with the same
or edited input. Each run's report lists every step with its status, a
preview of its output and its session cost.

| Run status | Meaning |
|---|---|
| `succeeded` | every step that ran succeeded (steps not taken do not count against it) |
| `partial` | some steps failed or were skipped |
| `failed`, `cancelled` | the run stopped |

A run works on its own `pipeline/<name>-<id>` git branch; steps commit there
without a review each. When every step has settled, the run gets one final
review (`settings.final_review`, on by default) and merges into the room's
working branch. A run with no file changes merges nothing; failed and
cancelled runs keep their branch unmerged.

| Setting | Default | Meaning |
|---|---|---|
| `final_review` | `true` | review the run's file changes once before they merge; `false` merges directly |
| `run_timeout_min` | 480 | the whole run's working time; time spent waiting on a person does not count |
| `inputs_token_limit` | 30000 | the Inputs block limit per step |
| `release_queue_while_waiting` | `false` | let the room's next run start while this one waits for a person |

## Triggers

The **Triggers** tab of a pipeline starts runs without a person:

- **Schedule** — a five-field cron expression or a calendar rule (every N
  hours, days, weeks or months, chosen weekdays, the n-th or last weekday, the
  last working day, an end date or a number of runs). Schedules use the time
  zone in Settings → Profile (UTC when unset), fire at least 5 minutes apart,
  and after downtime run only the latest missed slot.
- **Webhook** — `POST /api/v1/rooms/{room}/pipelines/{id}/webhook/{trigger}`,
  authenticated by an HMAC-SHA256 signature (`X-Legion-Signature-256`, or
  GitHub's `X-Hub-Signature-256`) or by the trigger's key as a token. Filters,
  an input map from the payload, a delivery id for de-duplication and a rate
  limit are set per trigger. The tab shows the URL, the key (once) and a
  `curl` example.

Every run is paid work: agents' tokens, room hours and paid tools.

## Export and import

A template can be exported as JSON and imported into another room; on import
you bind its roles to that room's agents.
