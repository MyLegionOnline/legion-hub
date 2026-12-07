// @ts-check
// ChatMaster pipeline proposal card (internal design notes E7).
import { test, expect } from '@playwright/test';

const ROOM_ID = '11111111-1111-4111-8111-111111111111';
const AGENT_ID = '55555555-5555-4555-8555-555555555555';
const MASTER_ID = '66666666-6666-4666-8666-666666666666';
const PIPELINE_ID = '77777777-7777-4777-8777-777777777777';

const room = { id: ROOM_ID, name: 'Pipeline room', type: 'group', room_type: 'group', state: 'active' };

const spec = {
  input_schema: { type: 'object', properties: { since: { type: 'string' } }, required: ['since'] },
  roles: { analyst: { description: 'Summarizes' }, writer: {} },
  settings: { final_review: false, run_timeout_min: 60, max_cost_usd: null, inputs_token_limit: 30000, release_queue_while_waiting: false },
  nodes: [
    { key: 'digest', type: 'agent', role: 'analyst', prompt: 'Summarize {{input.since}}', join: 'all', retries: 0, depends_on: [] },
    { key: 'post', type: 'agent', role: 'writer', prompt: 'Post it', join: 'all', retries: 0, depends_on: ['digest'] },
  ],
};

function proposal(extra = {}) {
  return {
    id: 'proposal-1',
    event_type: 'PIPELINE_PROPOSED',
    content: '[Pipeline proposed (new pipeline): Commit digest]',
    sender_type: 'system',
    timestamp: '2026-12-06T10:00:00Z',
    metadata: {
      status: 'pending',
      name: 'Commit digest',
      description: 'Summarizes recent commits.',
      spec,
      roles: { analyst: AGENT_ID, writer: null },
      warnings: ['roles without an agent: writer (the person assigns them before saving)'],
      pipeline_id: null,
      base_version: null,
      ...extra,
    },
  };
}

async function installHarness(page, { history, saveResponses = [] }) {
  const state = { saveBodies: [], dismissed: 0 };
  await page.addInitScript(() => {
    class FakeSocket {
      static CONNECTING = 0;
      static OPEN = 1;
      static CLOSED = 3;
      constructor() { this.readyState = FakeSocket.OPEN; setTimeout(() => this.onopen?.(), 0); }
      send() {}
      close() { this.readyState = FakeSocket.CLOSED; this.onclose?.(); }
    }
    window.WebSocket = FakeSocket;
  });

  await page.route('**/api/v1/**', async route => {
    const request = route.request();
    const path = new URL(request.url()).pathname;
    const method = request.method();
    if (method === 'GET' && path === '/api/v1/rooms/') {
      await route.fulfill({ json: [room] });
    } else if (method === 'GET' && path === '/api/v1/users/me') {
      await route.fulfill({ json: { id: 'user-1', full_name: 'QA' } });
    } else if (method === 'GET' && path === `/api/v1/rooms/${ROOM_ID}/members`) {
      await route.fulfill({ json: { users: [], agents: [
        { id: AGENT_ID, name: 'analyst-bot', is_master: false },
        { id: MASTER_ID, name: 'master', is_master: true },
      ] } });
    } else if (method === 'GET' && path === `/api/v1/rooms/${ROOM_ID}/messages`) {
      await route.fulfill({ json: history });
    } else if (method === 'POST' && path === `/api/v1/rooms/${ROOM_ID}/open`) {
      await route.fulfill({ json: { room, workspace: { status: 'running' } } });
    } else if (method === 'GET' && path === `/api/v1/rooms/${ROOM_ID}/workspace`) {
      await route.fulfill({ json: { status: 'running' } });
    } else if (method === 'POST' && path === `/api/v1/rooms/${ROOM_ID}/pipelines/proposals/proposal-1/save`) {
      state.saveBodies.push(JSON.parse(request.postData() || '{}'));
      const next = saveResponses.shift() || { status: 200, json: { id: PIPELINE_ID, current_version: 1 } };
      await route.fulfill(next);
    } else if (method === 'POST' && path === `/api/v1/rooms/${ROOM_ID}/pipelines/proposals/proposal-1/dismiss`) {
      state.dismissed += 1;
      await route.fulfill({ json: { id: 'proposal-1', status: 'dismissed' } });
    } else {
      await route.fulfill({ json: [] });
    }
  });
  return state;
}

async function openRoom(page) {
  await page.addInitScript(() => localStorage.setItem('token', 'test-token'));
  await page.goto('/');
  await page.getByRole('button', { name: room.name }).click();
}

test('the person binds roles, renames and saves a proposed pipeline', async ({ page }) => {
  const state = await installHarness(page, { history: [proposal()] });
  await openRoom(page);

  const card = page.getByTestId('pipeline-proposal-card');
  await expect(card).toContainText('Commit digest');
  await expect(card).toContainText('New pipeline');
  await expect(card).toContainText('2 steps');
  await expect(card.getByTestId('pipeline-proposal-warnings')).toContainText('writer');

  // The ChatMaster is never offered for a role.
  const writer = card.getByTestId('pipeline-proposal-role-writer');
  await expect(writer.locator('option')).toHaveText(['— assign later —', 'analyst-bot']);
  await expect(card.getByTestId('pipeline-proposal-role-analyst')).toHaveValue(AGENT_ID);
  await writer.selectOption(AGENT_ID);

  await card.getByTestId('pipeline-proposal-graph-toggle').click();
  await expect(card.getByTestId('pipeline-graph')).toBeVisible();

  await card.getByTestId('pipeline-proposal-name').fill('Daily digest');
  await card.getByTestId('pipeline-proposal-save').click();
  await expect(card.getByTestId('pipeline-proposal-resolved')).toContainText('Saved as version 1');
  expect(state.saveBodies).toEqual([{
    name: 'Daily digest', roles: { analyst: AGENT_ID, writer: AGENT_ID }, force: false,
  }]);
  await expect(card.getByTestId('pipeline-proposal-open')).toBeVisible();
});

test('a stale change proposal asks before saving over the edits', async ({ page }) => {
  const state = await installHarness(page, {
    history: [proposal({ pipeline_id: PIPELINE_ID, base_version: 1, name: 'Commit digest' })],
    saveResponses: [{ status: 409, json: { detail: { code: 'stale', current_version: 2, base_version: 1,
      message: 'The pipeline changed since this proposal (v1 → v2); saving replaces those changes' } } }],
  });
  await openRoom(page);

  const card = page.getByTestId('pipeline-proposal-card');
  await expect(card).toContainText('saving makes version 2');
  await expect(card.getByTestId('pipeline-proposal-name')).toHaveCount(0);
  await card.getByTestId('pipeline-proposal-save').click();
  await expect(card).toContainText('The pipeline changed since this proposal');
  await card.getByTestId('pipeline-proposal-save-anyway').click();
  await expect(card.getByTestId('pipeline-proposal-resolved')).toContainText('Saved as version 1');
  expect(state.saveBodies.map(b => b.force)).toEqual([false, true]);
});

test('dismissed and saved proposals stay resolved from history', async ({ page }) => {
  const state = await installHarness(page, { history: [proposal()] });
  await openRoom(page);
  const card = page.getByTestId('pipeline-proposal-card');
  await card.getByTestId('pipeline-proposal-dismiss').click();
  await expect(card.getByTestId('pipeline-proposal-resolved')).toContainText('Dismissed');
  expect(state.dismissed).toBe(1);
});

test('a proposal saved earlier shows its version and no buttons', async ({ page }) => {
  await installHarness(page, {
    history: [proposal({ status: 'saved', saved_pipeline_id: PIPELINE_ID, saved_version: 3 })],
  });
  await openRoom(page);
  const card = page.getByTestId('pipeline-proposal-card');
  await expect(card.getByTestId('pipeline-proposal-resolved')).toContainText('Saved as version 3');
  await expect(card.getByTestId('pipeline-proposal-save')).toHaveCount(0);
});
