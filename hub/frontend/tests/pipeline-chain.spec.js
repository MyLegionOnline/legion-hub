import { test, expect } from '@playwright/test';

// Chain triggers (internal design notes E4): run
// "Record check" after "Site check" ends; a loop comes back from the API; the
// run B shows the run A that started it; A shows "Runs next: B"; ChatMaster's
// proposal card of the new type.

const room = {
  id: '77777777-7777-4777-8777-777777777790',
  name: 'Chain room',
  type: 'group',
  room_type: 'group',
  state: 'active',
};
const roomPath = `/api/v1/rooms/${room.id}`;
const agent = { id: '99999999-9999-4999-8999-999999999990', name: 'Writer', type: 'agent', is_master: false };
const nodes = [{ key: 'write', type: 'agent', role: 'worker', prompt: 'Go' }];
const siteCheck = {
  id: 'pl-a', room_id: room.id, name: 'Site check', description: '', current_version: 1,
  roles: { worker: agent.id }, last_run: null, warnings: [], downstream: [],
  spec: { input_schema: { type: 'object', properties: {} }, roles: { worker: {} }, nodes },
};
const recordCheck = {
  id: 'pl-b', room_id: room.id, name: 'Record check', description: '', current_version: 1,
  roles: { worker: agent.id }, last_run: null, warnings: [], downstream: [],
  spec: {
    input_schema: { type: 'object', properties: { problems: { type: 'array' }, channel: { type: 'string' } } },
    roles: { worker: {} }, nodes,
  },
};
const sourceRun = {
  id: 'aaaaaaaa-0000-4000-8000-000000000001', pipeline_id: 'pl-a', pipeline_name: 'Site check', version: 1,
  room_id: room.id, status: 'partial', trigger_type: 'manual', source: null, input: {},
  queued_at: '2026-12-20T10:00:00Z', started_at: '2026-12-20T10:00:01Z', finished_at: '2026-12-20T10:02:00Z',
  report: null, nodes: {}, tasks: [],
};
const chainedRun = {
  id: 'bbbbbbbb-0000-4000-8000-000000000002', pipeline_id: 'pl-b', pipeline_name: 'Record check', version: 1,
  room_id: room.id, status: 'succeeded', trigger_type: 'pipeline',
  source: { pipeline_id: 'pl-a', pipeline_name: 'Site check', run_id: sourceRun.id, status: 'partial', trigger_id: 'ch-1', depth: 1 },
  input: { problems: ['disk 95%'], channel: 'ops' },
  queued_at: '2026-12-20T10:02:05Z', started_at: '2026-12-20T10:02:06Z', finished_at: '2026-12-20T10:03:00Z',
  report: null, nodes: {}, tasks: [],
};

async function installHarness(page) {
  const state = { triggers: [], posts: [], patches: [], deleted: false, linked: false };
  await page.addInitScript(() => {
    localStorage.setItem('token', 'test-token');
    window.WebSocket = class {
      static OPEN = 1;
      static CLOSED = 3;
      constructor() { this.readyState = 1; setTimeout(() => this.onopen?.(), 0); }
      send() {}
      close() { this.readyState = 3; }
    };
  });

  const withLinks = (p) => (p.id === 'pl-a' && state.linked
    ? { ...p, downstream: [{ pipeline_id: 'pl-b', pipeline_name: 'Record check', trigger_id: 'ch-1', enabled: true, statuses: ['succeeded', 'partial'] }] }
    : p);

  await page.route('**/api/v1/**', async route => {
    const request = route.request();
    const path = new URL(request.url()).pathname;
    const method = request.method();
    if (path === '/api/v1/agents/') return route.fulfill({ json: [{ id: agent.id, nickname: 'Writer', agent_type: 'internal' }] });
    if (path === '/api/v1/users/me') return route.fulfill({ json: { id: 'user-1', full_name: 'QA', timezone: 'UTC' } });
    if (path === '/api/v1/rooms/') return route.fulfill({ json: [room] });
    if (path === `${roomPath}/open`) return route.fulfill({ json: { room, workspace: { status: 'running' } } });
    if (path === `${roomPath}/workspace`) return route.fulfill({ json: { status: 'running' } });
    if (path === `${roomPath}/members`) return route.fulfill({ json: { agents: [agent], users: [] } });
    if (path === `${roomPath}/messages`) return route.fulfill({ json: [] });
    if (path === `${roomPath}/pipelines` && method === 'GET') {
      return route.fulfill({ json: [siteCheck, recordCheck].map(withLinks).map(({ spec, ...rest }) => rest) });
    }
    if (path === `${roomPath}/pipelines/pl-a`) return route.fulfill({ json: withLinks(siteCheck) });
    if (path === `${roomPath}/pipelines/pl-b`) return route.fulfill({ json: recordCheck });
    if (path === `${roomPath}/pipelines/pl-a/runs`) return route.fulfill({ json: [sourceRun] });
    if (path === `${roomPath}/pipelines/pl-b/runs`) return route.fulfill({ json: state.linked ? [chainedRun] : [] });
    if (path === `${roomPath}/pipeline-runs/${sourceRun.id}`) return route.fulfill({ json: sourceRun });
    if (path === `${roomPath}/pipeline-runs/${chainedRun.id}`) return route.fulfill({ json: chainedRun });
    if (path.match(/\/pipelines\/pl-[ab]\/versions\/1$/)) {
      return route.fulfill({ json: { version: 1, spec: path.includes('pl-a') ? siteCheck.spec : recordCheck.spec } });
    }

    if (path === `${roomPath}/pipelines/pl-b/triggers` && method === 'POST') {
      const body = request.postDataJSON();
      state.posts.push(body);
      if (state.posts.length === 1) {
        return route.fulfill({ status: 422, json: { detail: {
          message: 'The trigger would form a loop',
          errors: ['trigger would form a loop: Site check → Record check → Site check'],
          loop: ['pl-a', 'pl-b', 'pl-a'],
        } } });
      }
      const trig = {
        id: 'ch-1', pipeline_id: 'pl-b', type: 'pipeline_finished',
        source_pipeline_id: body.source_pipeline_id,
        source_pipeline: { id: 'pl-a', name: 'Site check', archived: false },
        statuses: body.statuses, filters: body.filters, input_map: body.input_map, input: body.input,
        max_runs_per_hour: body.max_runs_per_hour, enabled: true,
        last_event: {
          at: '2026-12-20T10:02:05Z', result: 'queued', detail: null,
          source_run_id: sourceRun.id, source_status: 'partial', run_id: chainedRun.id,
        },
        last_fired_at: '2026-12-20T10:02:05Z', last_run_id: chainedRun.id, last_error: null,
      };
      state.triggers = [trig];
      state.linked = true;
      return route.fulfill({ status: 201, json: trig });
    }
    if (path === `${roomPath}/pipelines/pl-b/triggers`) return route.fulfill({ json: state.triggers });
    if (path === `${roomPath}/pipelines/pl-b/triggers/ch-1` && method === 'PATCH') {
      const body = request.postDataJSON();
      state.patches.push(body);
      state.triggers[0] = { ...state.triggers[0], ...body };
      return route.fulfill({ json: state.triggers[0] });
    }
    if (path === `${roomPath}/pipelines/pl-b/triggers/ch-1` && method === 'DELETE') {
      state.deleted = true;
      state.triggers = [];
      return route.fulfill({ status: 204, body: '' });
    }
    return route.fulfill({ json: [] });
  });
  return state;
}

test('add an "after pipeline" trigger, see the loop refused, follow the link both ways', async ({ page }) => {
  const state = await installHarness(page);
  page.on('dialog', dialog => dialog.accept());
  await page.goto('/');
  await page.getByRole('button', { name: room.name, exact: true }).click();
  await page.getByRole('button', { name: 'Pipelines', exact: true }).click();
  await page.getByTestId('pipeline-row').getByText('Record check').click();
  await page.getByRole('button', { name: 'Triggers', exact: true }).click();

  const chains = page.getByTestId('pipeline-chains');
  await expect(chains.getByText('No chain triggers yet.')).toBeVisible();
  await chains.getByRole('button', { name: 'Add "after pipeline" trigger' }).click();
  const form = page.getByTestId('pipeline-chain-form');

  // The picker offers the other pipeline, not this one.
  const source = form.getByLabel('Run after');
  await expect(source.locator('option')).toHaveText(['Pick a pipeline…', 'Site check']);
  await expect(form.getByRole('button', { name: 'Save', exact: true })).toBeDisabled();
  await source.selectOption('pl-a');
  await form.getByLabel('Partly done').check();

  await form.getByRole('button', { name: '+ condition' }).click();
  await form.getByLabel('Filter path').fill('outputs.check.ok');
  await form.getByLabel('Filter value').fill('false');
  await form.getByRole('button', { name: '+ field' }).click();
  await form.getByLabel('Input field').fill('problems');
  await form.getByLabel('Run path').fill('outputs.check.problems');
  await form.getByLabel('Fixed input', { exact: false }).fill('{"channel": "ops"}');
  await form.getByLabel('Runs per hour', { exact: false }).fill('10');

  // The API refuses a loop: the message names it.
  await form.getByRole('button', { name: 'Save', exact: true }).click();
  await expect(form.getByTestId('chain-error')).toContainText('Site check → Record check → Site check');

  await form.getByRole('button', { name: 'Save', exact: true }).click();
  expect(state.posts[1]).toEqual({
    type: 'pipeline_finished',
    source_pipeline_id: 'pl-a',
    statuses: ['succeeded', 'partial'],
    filters: [{ path: 'outputs.check.ok', op: 'eq', value: false }],
    input_map: { problems: 'outputs.check.problems' },
    input: { channel: 'ops' },
    max_runs_per_hour: 10,
  });

  const row = chains.getByTestId('pipeline-chain-row');
  await expect(row.getByTestId('pipeline-chain-summary')).toHaveText('After Site check ends: Succeeded, Partly done');
  await expect(row).toContainText('outputs.check.ok = false');
  await expect(row).toContainText('problems ← outputs.check.problems');
  await expect(row).toContainText('up to 10 runs/hour');
  await expect(row.getByTestId('pipeline-chain-last')).toContainText('source run Partly done, run queued');
  // Schedules do not list it.
  await expect(page.getByTestId('pipeline-triggers').getByText('No schedules yet.')).toBeVisible();

  await row.getByLabel('Chain trigger enabled').click();
  await expect(row).toContainText('off');
  expect(state.patches).toEqual([{ enabled: false }]);

  // The run it started names its source and opens the source run.
  await page.getByRole('button', { name: 'Runs', exact: true }).click();
  const runRow = page.getByTestId('pipeline-run-row');
  await expect(runRow.getByTestId('pipeline-run-source')).toHaveText('after Site check');
  await runRow.click();
  const src = page.getByTestId('pipeline-run-detail-source');
  await expect(src).toContainText('after Site check');
  await expect(src).toContainText('(Partly done)');
  await src.getByRole('button', { name: 'run aaaaaaaa' }).click();

  // Site check, its run open; back on the pipeline: "Runs next: Record check".
  const view = page.getByTestId('pipeline-view');
  await expect(view.getByRole('heading', { level: 2 })).toContainText('Site check');
  await expect(page.getByTestId('pipeline-run-detail')).toContainText(sourceRun.id);
  await page.getByTestId('pipeline-run-detail').getByRole('button', { name: 'Back', exact: true }).click();
  const next = page.getByTestId('pipeline-runs-next');
  await expect(next).toContainText('Runs next:');
  await next.getByRole('button', { name: 'Record check' }).click();
  await expect(view.getByRole('heading', { level: 2 })).toContainText('Record check');

  await page.getByRole('button', { name: 'Triggers', exact: true }).click();
  await chains.getByTestId('pipeline-chain-row').getByRole('button', { name: 'Remove' }).click();
  await expect(chains.getByText('No chain triggers yet.')).toBeVisible();
  expect(state.deleted).toBe(true);
});

test('ChatMaster proposes an "after pipeline" trigger: the card shows the source and saves', async ({ page }) => {
  const card = {
    id: 'tp-9',
    event_type: 'PIPELINE_TRIGGER_PROPOSED',
    content: '[Trigger proposed (new chain trigger) for pipeline: Record check]',
    sender_type: 'system',
    timestamp: '2026-12-20T10:00:00Z',
    metadata: {
      status: 'pending', action: 'create', type: 'pipeline_finished', pipeline_id: 'pl-b', pipeline_name: 'Record check',
      trigger_id: null, note: 'Write the result down after each check',
      chain: {
        source_pipeline_id: 'pl-a', source_pipeline_name: 'Site check', statuses: ['succeeded', 'failed'],
        filters: [], input_map: { problems: 'outputs.check.problems' }, input: {}, max_runs_per_hour: 20,
      },
      changes: { source_pipeline_id: 'pl-a', statuses: ['succeeded', 'failed'], input_map: { problems: 'outputs.check.problems' } },
    },
  };
  const saved = [];
  await page.addInitScript(() => {
    localStorage.setItem('token', 'test-token');
    window.WebSocket = class {
      static OPEN = 1;
      static CLOSED = 3;
      constructor() { this.readyState = 1; setTimeout(() => this.onopen?.(), 0); }
      send() {}
      close() { this.readyState = 3; }
    };
  });
  await page.route('**/api/v1/**', async route => {
    const path = new URL(route.request().url()).pathname;
    if (path === '/api/v1/rooms/') return route.fulfill({ json: [room] });
    if (path === '/api/v1/users/me') return route.fulfill({ json: { id: 'user-1', full_name: 'QA' } });
    if (path === `${roomPath}/messages`) return route.fulfill({ json: [card] });
    if (path === `${roomPath}/open`) return route.fulfill({ json: { room, workspace: { status: 'running' } } });
    if (path === `${roomPath}/workspace`) return route.fulfill({ json: { status: 'running' } });
    if (path === `${roomPath}/members`) return route.fulfill({ json: { agents: [], users: [] } });
    if (path.endsWith('/trigger-proposals/tp-9/save')) {
      saved.push('tp-9');
      return route.fulfill({ json: { id: 'ch-1', type: 'pipeline_finished' } });
    }
    return route.fulfill({ json: [] });
  });
  await page.goto('/');
  await page.getByRole('button', { name: room.name }).click();

  const el = page.getByTestId('pipeline-trigger-proposal-card');
  await expect(el).toContainText('"After pipeline" trigger proposal');
  await expect(el).toContainText('Record check');
  const details = el.getByTestId('pipeline-trigger-proposal-details');
  await expect(details).toContainText('After Site check ends: Succeeded, Failed');
  await expect(details).toContainText('Run input from the finished run: problems ← outputs.check.problems');
  await expect(details).toContainText('up to 20 runs/hour');
  await el.getByTestId('pipeline-trigger-proposal-save').click();
  await expect(el.getByTestId('pipeline-trigger-proposal-resolved')).toContainText('Created');
  expect(saved).toEqual(['tp-9']);
});
