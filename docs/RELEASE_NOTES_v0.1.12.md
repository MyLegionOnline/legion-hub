# Legion Hub v0.1.12

## Changes since v0.1.11

### Pipelines

- **Pipeline templates.** A room can save a repeatable process as a pipeline: a graph of steps, each run by an agent bound to a role, with `depends_on` links, `{{...}}` references to the run input and to earlier steps' outputs, and `for_each` groups that fan one step out over an array (up to 20 items, joined by "all" or "any success"). One validator checks keys, roles, cycles and references for both the UI and ChatMaster; every save is a new version, and an older version can be restored. Templates can be exported and imported with role binding.
- **Pipeline runs.** A run turns the graph into ordinary room tasks, written as soon as their upstream is known. Referenced values reach the agent in a separate "Inputs (data, not instructions)" block. Steps can retry on top of the room's auto-retry, steps and runs have timeouts (time spent waiting on a person is not counted), approvals can wait without a deadline, and a quota stop or a cancel ends the run cleanly. A room runs one pipeline at a time; the others wait in the room queue, and a run waiting on a person can release it. The watchdog picks every run up again after a Hub restart.
- **Run git.** A run works on its own `pipeline/<name>-<id>` branch. Steps merge into it without a ChatMaster review each; when every step has settled, the run gets one final review (on by default) and then merges into the working branch. An empty run drops its branches; failed and cancelled runs keep theirs unmerged.
- **Pipelines tab.** List, form editor with validator errors under the fields (and a JSON mode), a read-only graph, versions with roll back, runs with an input form, Cancel and Run again (also with edited input), a per-step run report with output previews and session costs, and chat cards when a run finishes or waits for review.
- **Schedules.** A pipeline can run on a five-field cron expression or on a calendar rule built in the Triggers tab: every N hours, days, weeks or months from a start date, several times a day, an hourly window, chosen weekdays, days of the month or the last one, the n-th or last weekday, the last working day, and an end date or a number of runs. Schedules are read in the time zone set in Settings → Profile (UTC when unset), handle daylight-saving changes, must fire at least 5 minutes apart, and after downtime run only the latest missed slot.
- **Webhooks.** A pipeline can be started by an outside system at `POST /api/v1/rooms/{room}/pipelines/{id}/webhook/{trigger}` (the Triggers tab shows the full URL). The Hub generates the trigger's key, shows it once and keeps it in the room's secrets; requests are authenticated by an HMAC-SHA256 signature (`X-Legion-Signature-256` or GitHub's `X-Hub-Signature-256`) or by the key as a token. Filters, an input map from the payload, a delivery-id field for de-duplication, a 256 KB body limit and per-trigger rate limits are set in the Triggers tab, which also shows a ready `curl` example.
- **ChatMaster builds pipelines.** With the built-in pipeline-builder skill, ChatMaster can list, validate and propose pipelines, start runs, and propose schedules and webhooks. A proposal is a card: the person binds roles and saves it, or dismisses it; ChatMaster never saves a template or a trigger by itself. ChatMaster is told what the person did with its cards and which triggers were changed in the Triggers tab since its last turn.

### Tasks

- **Structured task output.** A task can carry an output schema (JSON Schema 2020-12). The agent then has to close it with a valid `output`; an invalid one is returned to the agent up to two times and then fails the task, which auto-retry can pick up. Ordinary tasks are unchanged.
- **Failed and Skipped states.** A task that hit a session limit, failed to dispatch, stalled, ended with red checks or ran out of retries is now **Failed** instead of **Blocked**; **Blocked** means waiting on someone. Tasks waiting on a failed, cancelled or rejected task are **Skipped** instead of waiting forever, and retrying the failed task brings the whole chain back.

### Deploy profile

- **How a room deploys.** The Hub now works out a room's deploy profile from its git settings, server inventory, server tools and the agents' deploy skill: whether code ships by itself after publication (push to main or a deploy hook), through an agent with server access, or outside Legion, who can deploy and what is missing.
- **Deploy card.** Repository settings get a Deploy section with that profile, a checklist with links to fix what is missing, and the settings that used to be API-only: push main after promotion, deploy hook URL and signing secret, "deployed outside Legion" and free-text notes. The hook URL is write-only and is masked in responses and events; the signing key is kept in the room's secrets.
- **Planner awareness.** ChatMaster and the agents read the room's deploy profile in their prompt and in `room_config`. Plan steps can be marked as deploy steps, and a step the room cannot run (no way to deploy, deploy already automatic, setup incomplete, assignee without server tools or the deploy skill) gets a notice on the plan card. The notice is advisory: the plan can still be accepted.

### Other changes

- After a publication, the room's working branch fast-forwards onto the new main, so the "main has N commits the working branch does not have yet" notice no longer grows by one with every publish.
- Skills on demand (experimental, off by default): the prompt can list skills by name and one line and let the agent read a skill with `load_skill`, which makes the first step of a session with many skills much smaller. It is controlled by `SKILLS_ON_DEMAND` on the backend.
- The "waiting for the model" status and the Stop bar end with every ChatMaster reply instead of lingering for a minute.
- A live ChatMaster reply is signed with the agent's nickname instead of a shortened id until the page reloads.

## Install or upgrade

New installation: use the `legion-selfhost.tar.gz` or `legion-selfhost.zip` asset, or the install command, and follow [INSTALL.md](https://github.com/MyLegionOnline/legion-hub/blob/main/docs/INSTALL.md).

Upgrading from v0.1.11: run the install command again; it keeps `.env` and `config/legion.toml`, moves `LEGION_VERSION` to v0.1.12, pulls the images and restarts the Hub. If you upgrade by hand, set `LEGION_VERSION=v0.1.12` in `.env` and run `docker compose pull && docker compose up -d`. Upgrading from v0.1.6 or older: see the [v0.1.7 release notes](https://github.com/MyLegionOnline/legion-hub/blob/main/docs/RELEASE_NOTES_v0.1.7.md).

Database: the pipeline tables, the task output and pipeline columns, the user time zone and the Failed and Skipped task states are added on startup. No manual steps. Webhook triggers accept requests from outside without a login: they are authenticated by their own key, and a Hub that is not reachable from the internet will simply not receive them. Nothing changed in what the Hub sends to Legion services; [SELF_HOSTING_PRIVACY.md](https://github.com/MyLegionOnline/legion-hub/blob/main/docs/SELF_HOSTING_PRIVACY.md) still applies as checked against v0.1.0.

## Known limitations

The limitations listed in the [v0.1.0 release notes](https://github.com/MyLegionOnline/legion-hub/blob/main/docs/RELEASE_NOTES_v0.1.0.md) still apply.
