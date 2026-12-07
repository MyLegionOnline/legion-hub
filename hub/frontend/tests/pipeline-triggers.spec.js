import { test, expect } from '@playwright/test';

// Pipeline schedules (internal design notes E8, E10): add a cron
// schedule with a live preview and run input, turn it off, delete it; build a
// calendar rule in the schedule builder; open an old cron in the builder.

const room = {
  id: '77777777-7777-4777-8777-777777777777',
  name: 'Schedule room',
  type: 'group',
  room_type: 'group',
  state: 'active',
};
const roomPath = `/api/v1/rooms/${room.id}`;
const agent = { id: '99999999-9999-4999-8999-999999999999', name: 'Writer', type: 'agent', is_master: false };
const pipeline = {
  id: 'pl-1', room_id: room.id, name: 'Digest', description: '', current_version: 1,
  roles: { worker: agent.id }, last_run: null, warnings: [],
  spec: {
    input_schema: { type: 'object', required: ['topic'], properties: { topic: { type: 'string' } } },
    roles: { worker: {} },
    nodes: [{ key: 'write', type: 'agent', role: 'worker', prompt: 'Write about {{input.topic}}' }],
  },
};
const FIRES = ['2026-12-07T06:00:00Z', '2026-12-08T06:00:00Z', '2026-12-09T06:00:00Z', '2026-12-10T06:00:00Z', '2026-12-11T06:00:00Z'];

async function installHarness(page) {
  const state = { triggers: [], created: null, patches: [], deleted: false, previews: [] };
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
    const request = route.request();
    const path = new URL(request.url()).pathname;
    const method = request.method();
    if (path === '/api/v1/agents/') return route.fulfill({ json: [{ id: agent.id, nickname: 'Writer', agent_type: 'internal' }] });
    if (path === '/api/v1/users/me') return route.fulfill({ json: { id: 'user-1', full_name: 'QA', timezone: 'Europe/Moscow' } });
    if (path === '/api/v1/rooms/') return route.fulfill({ json: [room] });
    if (path === `${roomPath}/open`) return route.fulfill({ json: { room, workspace: { status: 'running' } } });
    if (path === `${roomPath}/workspace`) return route.fulfill({ json: { status: 'running' } });
    if (path === `${roomPath}/members`) return route.fulfill({ json: { agents: [agent], users: [] } });
    if (path === `${roomPath}/messages`) return route.fulfill({ json: [] });
    if (path === `${roomPath}/pipelines` && method === 'GET') {
      const { spec, ...rest } = pipeline;
      return route.fulfill({ json: [rest] });
    }
    if (path === `${roomPath}/pipelines/pl-1`) return route.fulfill({ json: pipeline });
    if (path === `${roomPath}/pipelines/pl-1/runs`) return route.fulfill({ json: [] });

    if (path === `${roomPath}/pipelines/schedule-preview`) {
      const { cron, rule } = request.postDataJSON();
      state.previews.push(request.postDataJSON());
      if (rule) {
        if (rule.freq === 'weekly' && !rule.weekdays?.length) {
          return route.fulfill({ json: { ok: false, error: 'weekdays: a weekly rule needs at least one weekday', timezone: 'Europe/Moscow', next_fires: [] } });
        }
        const normalized = { ...rule, start: rule.start || '2026-12-07', ...(rule.count ? { until: '2027-02-16' } : {}) };
        return route.fulfill({ json: { ok: true, error: null, timezone: 'Europe/Moscow', rule: normalized, rrule: 'FREQ=WEEKLY', next_fires: FIRES } });
      }
      if (cron.trim() === '* * * * *') {
        return route.fulfill({ json: { ok: false, error: 'runs must be at least 5 minutes apart', timezone: 'Europe/Moscow', next_fires: [] } });
      }
      return route.fulfill({ json: { ok: true, error: null, timezone: 'Europe/Moscow', next_fires: FIRES } });
    }
    if (path === `${roomPath}/pipelines/pl-1/triggers` && method === 'POST') {
      const body = request.postDataJSON();
      if (!body.input?.topic) {
        return route.fulfill({ status: 422, json: { detail: { message: 'The run input is not valid', errors: ["input: 'topic' is a required property"] } } });
      }
      state.created = body;
      const trig = {
        id: 'tr-1', pipeline_id: 'pl-1', type: 'cron', cron: state.created.cron || null, timezone: 'Europe/Moscow',
        rule: state.created.rule ? { ...state.created.rule, start: '2026-12-07', until: '2027-02-16' } : null,
        input: state.created.input, enabled: true, next_fire_at: FIRES[0], next_fires: FIRES,
        last_fired_at: null, last_run_id: null, last_error: null, last_skip: null,
      };
      state.triggers = [trig];
      return route.fulfill({ status: 201, json: trig });
    }
    if (path === `${roomPath}/pipelines/pl-1/triggers`) return route.fulfill({ json: state.triggers });
    if (path === `${roomPath}/pipelines/pl-1/triggers/tr-1` && method === 'PATCH') {
      const body = request.postDataJSON();
      state.patches.push(body);
      const enabled = body.enabled ?? state.triggers[0].enabled;
      state.triggers[0] = { ...state.triggers[0], ...body, enabled, next_fire_at: enabled ? FIRES[0] : null, next_fires: enabled ? FIRES : [] };
      return route.fulfill({ json: state.triggers[0] });
    }
    if (path === `${roomPath}/pipelines/pl-1/triggers/tr-1` && method === 'DELETE') {
      state.deleted = true;
      state.triggers = [];
      return route.fulfill({ status: 204, body: '' });
    }
    return route.fulfill({ json: [] });
  });
  return state;
}

test('add a schedule with a preview and input, turn it off, delete it', async ({ page }) => {
  const state = await installHarness(page);
  page.on('dialog', dialog => dialog.accept());
  await page.goto('/');
  await page.getByRole('button', { name: room.name, exact: true }).click();
  await page.getByRole('button', { name: 'Pipelines', exact: true }).click();
  await page.getByTestId('pipeline-row').getByText('Digest').click();
  await page.getByRole('button', { name: 'Triggers', exact: true }).click();
  const list = page.getByTestId('pipeline-triggers');
  await expect(list.getByText('No schedules yet.')).toBeVisible();

  await list.getByRole('button', { name: 'Add schedule' }).click();
  const form = page.getByTestId('pipeline-trigger-form');
  // The builder opens first; cron is the advanced mode.
  await expect(form.getByTestId('schedule-builder')).toBeVisible();
  await form.getByLabel('Repeat').selectOption('cron');
  const cron = form.getByLabel('Schedule', { exact: false });

  // Too often: the preview says why and Save is off.
  await cron.fill('* * * * *');
  await expect(form.getByTestId('pipeline-trigger-preview')).toContainText('5 minutes apart');
  await expect(form.getByRole('button', { name: 'Save', exact: true })).toBeDisabled();

  // A preset; the preview lists the next fires in the user's zone.
  await form.getByRole('button', { name: 'Weekdays 09:00' }).click();
  await expect(cron).toHaveValue('0 9 * * 1-5');
  await expect(form.getByTestId('pipeline-trigger-preview')).toContainText('Europe/Moscow');
  await expect(form.getByTestId('pipeline-trigger-preview').locator('li')).toHaveCount(5);

  // Input is checked against the template's input schema.
  await form.getByRole('button', { name: 'Save', exact: true }).click();
  await expect(form.getByTestId('trigger-error')).toContainText("'topic' is a required property");
  expect(state.created).toBeNull();
  await form.getByLabel('topic').fill('ai news');
  await form.getByRole('button', { name: 'Save', exact: true }).click();
  expect(state.created).toEqual({ cron: '0 9 * * 1-5', input: { topic: 'ai news' } });

  const row = list.getByTestId('pipeline-trigger-row');
  await expect(row).toContainText('0 9 * * 1-5');
  await expect(row).toContainText('Europe/Moscow');
  await expect(row.getByTestId('pipeline-trigger-next')).toBeVisible();

  // Off: no next fires.
  await row.getByLabel('Schedule enabled').click();
  await expect(row).toContainText('off');
  expect(state.patches).toEqual([{ enabled: false }]);
  await expect(row.getByTestId('pipeline-trigger-next')).toHaveCount(0);

  await row.getByRole('button', { name: 'Remove' }).click();
  await expect(list.getByText('No schedules yet.')).toBeVisible();
  expect(state.deleted).toBe(true);
});


async function openTriggers(page) {
  await page.goto('/');
  await page.getByRole('button', { name: room.name, exact: true }).click();
  await page.getByRole('button', { name: 'Pipelines', exact: true }).click();
  await page.getByTestId('pipeline-row').getByText('Digest').click();
  await page.getByRole('button', { name: 'Triggers', exact: true }).click();
  return page.getByTestId('pipeline-triggers');
}

test('build an every-other-Tuesday rule with an end in the schedule builder', async ({ page }) => {
  const state = await installHarness(page);
  const list = await openTriggers(page);
  await list.getByRole('button', { name: 'Add schedule' }).click();
  const form = page.getByTestId('pipeline-trigger-form');
  const builder = form.getByTestId('schedule-builder');

  // Default: weekly on weekdays at 09:00. No weekday → the preview says why.
  const days = builder.getByTestId('schedule-weekdays');
  for (const i of [0, 1, 2, 3, 4]) await days.locator('button').nth(i).click();
  await expect(days.locator('button[aria-pressed="true"]')).toHaveCount(0);
  await expect(form.getByTestId('pipeline-trigger-preview')).toContainText('at least one weekday');
  await expect(form.getByRole('button', { name: 'Save', exact: true })).toBeDisabled();

  await days.locator('button').nth(1).click(); // Tuesday
  await builder.getByLabel('Every').fill('2');
  await builder.getByLabel('At 1').fill('10:00');
  await builder.getByRole('radio', { name: 'After' }).check();
  await builder.getByLabel('Number of runs').fill('5');

  const summary = form.getByTestId('pipeline-trigger-summary');
  await expect(summary).toContainText('Every 2 weeks');
  await expect(summary).toContainText('at 10:00');
  await expect(summary).toContainText('5 runs');
  await expect(form.getByTestId('pipeline-trigger-preview').locator('li')).toHaveCount(5);
  expect(state.previews.at(-1)).toEqual({ rule: { freq: 'weekly', interval: 2, times: ['10:00'], weekdays: ['TU'], count: 5 } });

  await form.getByLabel('topic').fill('digest');
  await form.getByRole('button', { name: 'Save', exact: true }).click();
  expect(state.created).toEqual({
    rule: { freq: 'weekly', interval: 2, times: ['10:00'], weekdays: ['TU'], count: 5 }, input: { topic: 'digest' },
  });
  const row = list.getByTestId('pipeline-trigger-row');
  await expect(row.getByTestId('pipeline-trigger-schedule')).toContainText('Every 2 weeks');
});

test('monthly modes and hourly window send the right rule', async ({ page }) => {
  const state = await installHarness(page);
  const list = await openTriggers(page);
  await list.getByRole('button', { name: 'Add schedule' }).click();
  const form = page.getByTestId('pipeline-trigger-form');
  const builder = form.getByTestId('schedule-builder');
  const mode = form.getByLabel('Repeat');

  await mode.selectOption('monthly');
  await builder.getByRole('radio', { name: 'Last working day' }).check();
  await expect(form.getByTestId('pipeline-trigger-summary')).toContainText('last working day');
  expect(state.previews.at(-1).rule).toEqual({ freq: 'monthly', interval: 1, times: ['09:00'], monthly: { last_workday: true } });

  await builder.getByRole('radio', { name: 'On the' }).check();
  await builder.getByLabel('Which one in the month').selectOption('2');
  await builder.getByLabel('Days of the week').selectOption('FR');
  await expect(form.getByTestId('pipeline-trigger-summary')).toContainText('second');
  expect(state.previews.at(-1).rule.monthly).toEqual({ nth: 2, weekday: 'FR' });

  await builder.getByRole('radio', { name: 'On days' }).check();
  await builder.getByTestId('schedule-month-days').getByRole('button', { name: 'Last' }).click();
  await expect.poll(() => state.previews.at(-1).rule.monthly).toEqual({ days: [1, -1] });

  await mode.selectOption('hourly');
  await builder.getByLabel('Every').fill('3');
  await builder.getByText('Only between').click();
  await expect.poll(() => state.previews.at(-1).rule).toEqual({
    freq: 'hourly', interval: 3, minute: 0, window: { from: '09:00', to: '18:00' }, weekdays: ['MO', 'TU', 'WE', 'TH', 'FR'],
  });
  await expect(form.getByTestId('pipeline-trigger-summary')).toContainText('Every 3 hours');
});

test('an old cron opens in the builder, an exotic one in the advanced mode', async ({ page }) => {
  const state = await installHarness(page);
  const base = {
    pipeline_id: 'pl-1', type: 'cron', rule: null, timezone: 'Europe/Moscow', input: { topic: 'x' }, enabled: true,
    next_fire_at: FIRES[0], next_fires: FIRES, last_fired_at: null, last_run_id: null, last_error: null, last_skip: null,
  };
  state.triggers = [{ ...base, id: 'tr-1', cron: '30 8 * * 1-5' }, { ...base, id: 'tr-2', cron: '0 9 1-7 * 1' }];
  const list = await openTriggers(page);
  const rows = list.getByTestId('pipeline-trigger-row');
  await expect(rows).toHaveCount(2);

  await rows.nth(0).getByRole('button', { name: 'Edit' }).click();
  let form = page.getByTestId('pipeline-trigger-form');
  await expect(form.getByLabel('Repeat')).toHaveValue('weekly');
  await expect(form.getByLabel('At 1')).toHaveValue('08:30');
  await expect(form.getByTestId('pipeline-trigger-summary')).toContainText('weekdays');
  await form.getByRole('button', { name: 'Close' }).click();

  await rows.nth(1).getByRole('button', { name: 'Edit' }).click();
  form = page.getByTestId('pipeline-trigger-form');
  await expect(form.getByLabel('Repeat')).toHaveValue('cron');
  await expect(form.getByLabel('Schedule', { exact: false })).toHaveValue('0 9 1-7 * 1');
});
