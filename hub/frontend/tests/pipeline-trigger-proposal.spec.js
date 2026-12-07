// @ts-check
// ChatMaster schedule / webhook proposal cards (internal design notes E8/E9 follow-up).
import { test, expect } from '@playwright/test';

const ROOM_ID = '11111111-1111-4111-8111-111111111112';
const PIPELINE_ID = '77777777-7777-4777-8777-777777777779';
const room = { id: ROOM_ID, name: 'Trigger room', type: 'group', room_type: 'group', state: 'active' };
const hookPath = `/api/v1/rooms/${ROOM_ID}/pipelines/${PIPELINE_ID}/webhook/wh-1`;

const scheduleCard = {
  id: 'tp-1',
  event_type: 'PIPELINE_TRIGGER_PROPOSED',
  content: '[Trigger proposed (new schedule) for pipeline: Digest]',
  sender_type: 'system',
  timestamp: '2026-12-06T10:00:00Z',
  metadata: {
    status: 'pending', action: 'create', type: 'cron', pipeline_id: PIPELINE_ID, pipeline_name: 'Digest',
    trigger_id: null, cron: '0 9 * * 1-5', timezone: 'Europe/Moscow',
    next_fires: ['2026-12-07T06:00:00Z', '2026-12-08T06:00:00Z', '2026-12-09T06:00:00Z'],
    changes: { cron: '0 9 * * 1-5', input: { since: '1 day ago' } }, note: 'Every weekday morning',
  },
};
const webhookCard = {
  id: 'tp-2',
  event_type: 'PIPELINE_TRIGGER_PROPOSED',
  content: '[Trigger proposed (new webhook) for pipeline: Digest]',
  sender_type: 'system',
  timestamp: '2026-12-06T10:01:00Z',
  metadata: {
    status: 'pending', action: 'create', type: 'webhook', pipeline_id: PIPELINE_ID, pipeline_name: 'Digest',
    trigger_id: null, note: '',
    webhook: {
      auth: 'hmac', filters: [{ path: '$headers.X-GitHub-Event', op: 'eq', value: 'push' }],
      input_map: { since: 'head_commit.timestamp' }, input: {},
      idempotency_path: '$headers.X-GitHub-Delivery', max_runs_per_hour: 5,
    },
    changes: { input_map: { since: 'head_commit.timestamp' } },
  },
};
const changeCard = {
  id: 'tp-3',
  event_type: 'PIPELINE_TRIGGER_PROPOSED',
  content: '[Trigger proposed (change schedule) for pipeline: Digest]',
  sender_type: 'system',
  timestamp: '2026-12-06T10:02:00Z',
  metadata: {
    status: 'saved', action: 'update', type: 'cron', pipeline_id: PIPELINE_ID, pipeline_name: 'Digest',
    trigger_id: 'tr-9', cron: '0 9 * * 1-5', timezone: 'UTC', next_fires: [], changes: { enabled: false },
  },
};

async function installHarness(page) {
  const state = { saved: [], dismissed: [] };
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
    const base = `/api/v1/rooms/${ROOM_ID}`;
    if (path === '/api/v1/rooms/') return route.fulfill({ json: [room] });
    if (path === '/api/v1/users/me') return route.fulfill({ json: { id: 'user-1', full_name: 'QA' } });
    if (path === `${base}/messages`) return route.fulfill({ json: [scheduleCard, webhookCard, changeCard] });
    if (path === `${base}/open`) return route.fulfill({ json: { room, workspace: { status: 'running' } } });
    if (path === `${base}/workspace`) return route.fulfill({ json: { status: 'running' } });
    if (path === `${base}/members`) return route.fulfill({ json: { agents: [], users: [] } });
    const m = path.match(/trigger-proposals\/(tp-\d)\/(save|dismiss)$/);
    if (m && method === 'POST') {
      const [, id, action] = m;
      if (action === 'dismiss') {
        state.dismissed.push(id);
        return route.fulfill({ json: { id, status: 'dismissed' } });
      }
      state.saved.push(id);
      if (id === 'tp-2') {
        return route.fulfill({ json: { id: 'wh-1', type: 'webhook', path: hookPath, auth: 'hmac', secret: 'lwh_card_key' } });
      }
      return route.fulfill({ json: { id: 'tr-1', type: 'cron', cron: '0 9 * * 1-5' } });
    }
    return route.fulfill({ json: [] });
  });
  return state;
}

test('the person creates a proposed schedule and webhook; the key shows once on the card', async ({ page }) => {
  const state = await installHarness(page);
  await page.goto('/');
  await page.getByRole('button', { name: room.name }).click();

  const cards = page.getByTestId('pipeline-trigger-proposal-card');
  await expect(cards).toHaveCount(3);
  const schedule = cards.nth(0);
  await expect(schedule).toContainText('Schedule proposal');
  await expect(schedule).toContainText('Every weekday morning');
  await expect(schedule.getByTestId('pipeline-trigger-proposal-details')).toContainText('0 9 * * 1-5');
  await expect(schedule.getByTestId('pipeline-trigger-proposal-details')).toContainText('"since":"1 day ago"');
  await expect(schedule.getByTestId('pipeline-trigger-proposal-next')).toContainText('Europe/Moscow');
  await schedule.getByTestId('pipeline-trigger-proposal-save').click();
  await expect(schedule.getByTestId('pipeline-trigger-proposal-resolved')).toContainText('Created');

  const hook = cards.nth(1);
  await expect(hook).toContainText('Webhook proposal');
  const details = hook.getByTestId('pipeline-trigger-proposal-details');
  await expect(details).toContainText('$headers.X-GitHub-Event eq "push"');
  await expect(details).toContainText('since ← head_commit.timestamp');
  await expect(details).toContainText('up to 5 runs/hour');
  await expect(hook.getByTestId('pipeline-webhook-secret')).toHaveCount(0);
  await hook.getByTestId('pipeline-trigger-proposal-save').click();
  await expect(hook.getByTestId('pipeline-webhook-secret-value')).toHaveText('lwh_card_key');
  await expect(hook.getByTestId('pipeline-webhook-secret')).toContainText(hookPath);
  await hook.getByTestId('pipeline-webhook-secret').getByRole('button', { name: 'Close' }).click();
  await expect(hook.getByTestId('pipeline-webhook-secret')).toHaveCount(0);
  expect(state.saved).toEqual(['tp-1', 'tp-2']);

  // An applied change shows what it did and no buttons.
  const change = cards.nth(2);
  await expect(change).toContainText('Schedule change proposal');
  await expect(change.getByTestId('pipeline-trigger-proposal-details')).toContainText('turn off');
  await expect(change.getByTestId('pipeline-trigger-proposal-resolved')).toContainText('Applied');
  await expect(change.getByTestId('pipeline-trigger-proposal-save')).toHaveCount(0);
});
