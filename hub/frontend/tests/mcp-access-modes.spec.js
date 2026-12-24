// @ts-check
// MCP access modes in the room (internal design notes, E5):
// the Ask / Confirm / Trusted switch, the MCP_ELICITATION form card and card
// statuses taken from MCP_ACCESS_DECISION events.
import { test, expect } from '@playwright/test';

const ROOM_ID = '11111111-1111-4111-8111-111111111111';
const SESSION_ID = '22222222-2222-4222-8222-222222222222';
const ITEM_ID = '33333333-3333-4333-8333-333333333333';
const QUESTION_ID = '44444444-4444-4444-8444-444444444444';
const CONFIRM_QUESTION_ID = '55555555-5555-4555-8555-555555555555';

const room = { id: ROOM_ID, name: 'Trading room', room_type: 'group', creator_id: 'user-1', state: 'active' };
const server = { id: ITEM_ID, type: 'mcp', status: 'active', name: 'trading-mcp', origin: 'market' };

/** The Hub stores naive UTC timestamps (no "Z"). */
function naiveUtcNow() {
  return new Date().toISOString().replace('Z', '');
}

function elicitationCard({ schema } = {}) {
  return {
    id: 'elicitation-message',
    event_type: 'MCP_ELICITATION',
    content: "MCP server 'trading-mcp' asks while running 'open_position':\nConfirm the order",
    sender_type: 'system',
    timestamp: naiveUtcNow(),
    metadata: {
      installed_item_id: ITEM_ID,
      server: 'trading-mcp',
      tool: 'open_position',
      mode: 'ask',
      message: 'Confirm the order',
      requestedSchema: schema || {
        type: 'object',
        properties: {
          size: { type: 'number', title: 'Position size', minimum: 0.001 },
          side: { type: 'string', enum: ['long', 'short'], enumNames: ['Long', 'Short'], default: 'long' },
          reduce_only: { type: 'boolean', title: 'Reduce only' },
          note: { type: 'string', title: 'Note' },
        },
        required: ['size', 'side'],
      },
      options: ['Accept', 'Decline'],
      question_id: QUESTION_ID,
      session_id: SESSION_ID,
      timeout_seconds: 270,
    },
  };
}

function confirmCard() {
  return {
    id: 'confirm-message',
    event_type: 'AGENT_QUESTION',
    content: "The agent wants to call 'set_leverage' on MCP server 'trading-mcp'.",
    sender_type: 'system',
    timestamp: naiveUtcNow(),
    metadata: {
      questions: [{
        question: "The agent wants to call 'set_leverage' on MCP server 'trading-mcp'.",
        header: 'MCP access',
        options: [
          { label: 'Allow', description: 'Run exactly this call now.' },
          { label: 'Allow All', description: 'Run and stop asking.' },
          { label: 'Deny', description: 'Do not run.' },
        ],
      }],
      mcp_access: { installed_item_id: ITEM_ID, server: 'trading-mcp', tool: 'set_leverage' },
      question_id: CONFIRM_QUESTION_ID,
      session_id: SESSION_ID,
      timeout_seconds: 300,
    },
  };
}

function decision({ id = 'decision', questionId = QUESTION_ID, stage = 'elicitation', action, decidedBy = 'user', answer, tool = 'open_position' }) {
  return {
    id,
    event_type: 'MCP_ACCESS_DECISION',
    content: `MCP trading-mcp: '${tool}' ${stage === 'pre_call' ? 'call' : 'question'} — ${action}`,
    sender_type: 'system',
    timestamp: naiveUtcNow(),
    metadata: {
      installed_item_id: ITEM_ID, server: 'trading-mcp', tool, mode: 'ask', stage,
      decided_by: decidedBy, action, ...(questionId ? { question_id: questionId } : {}),
      ...(decidedBy === 'user' ? { user_id: 'user-1' } : {}),
      ...(answer ? { answer } : {}),
    },
  };
}

async function installHarness(page, { history = [], mode = 'ask', answerStatus = 200, answerDetail } = {}) {
  const state = { history, mode, answers: [], accessPuts: [] };
  await page.addInitScript(() => {
    window.__mcpSockets = [];
    class McpSocket {
      static CONNECTING = 0;
      static OPEN = 1;
      static CLOSED = 3;
      constructor() {
        this.readyState = McpSocket.OPEN;
        window.__mcpSockets.push(this);
        setTimeout(() => this.onopen?.(), 0);
      }
      send() {}
      close() { this.readyState = McpSocket.CLOSED; this.onclose?.(); }
    }
    window.WebSocket = McpSocket;
    // A JWT-shaped token whose subject is user-1 (the card says "by you").
    const payload = btoa(JSON.stringify({ sub: 'user-1' })).replace(/=+$/, '');
    localStorage.setItem('token', `x.${payload}.y`);
  });
  await page.route('**/api/v1/**', async route => {
    const request = route.request();
    const path = new URL(request.url()).pathname;
    const method = request.method();
    if (method === 'GET' && path === '/api/v1/agents/') return route.fulfill({ json: [] });
    if (method === 'GET' && path === '/api/v1/rooms/') return route.fulfill({ json: [room] });
    if (method === 'GET' && path === '/api/v1/users/me') return route.fulfill({ json: { id: 'user-1', full_name: 'QA' } });
    if (method === 'GET' && path === `/api/v1/rooms/${ROOM_ID}/messages`) return route.fulfill({ json: state.history });
    if (method === 'GET' && path === '/api/v1/user-installed-items/') return route.fulfill({ json: [server] });
    if (method === 'GET' && path === `/api/v1/rooms/${ROOM_ID}/mcp-servers`) {
      return route.fulfill({ json: [{ ...server, agent_scope: { mode: 'all', agent_ids: [] }, access_mode: { mode: state.mode } }] });
    }
    if (method === 'GET' && path === '/api/v1/personal-mcps') return route.fulfill({ json: [] });
    if (method === 'PUT' && path === `/api/v1/rooms/${ROOM_ID}/mcp-servers/${ITEM_ID}/access`) {
      const body = request.postDataJSON();
      state.accessPuts.push(body);
      state.mode = body.mode;
      return route.fulfill({ json: { mode: body.mode } });
    }
    if (method === 'POST' && path.startsWith(`/api/v1/rooms/${ROOM_ID}/questions/`)) {
      state.answers.push({ path, body: request.postDataJSON() });
      if (answerStatus !== 200) return route.fulfill({ status: answerStatus, json: { detail: answerDetail || 'error' } });
      return route.fulfill({ json: { status: 'ok' } });
    }
    if (method === 'POST' && path === `/api/v1/rooms/${ROOM_ID}/open`) {
      return route.fulfill({ json: { room, workspace: { room_id: ROOM_ID, status: 'running' } } });
    }
    if (method === 'GET' && path === `/api/v1/rooms/${ROOM_ID}/workspace`) return route.fulfill({ json: { status: 'running' } });
    return route.fulfill({ json: [] });
  });
  return state;
}

async function openRoom(page) {
  await page.goto('/');
  await page.getByRole('button', { name: /Trading room/ }).click();
}

async function pushFrame(page, message) {
  await page.evaluate(({ message, roomId }) => {
    const socket = window.__mcpSockets.at(-1);
    socket?.onmessage?.({ data: JSON.stringify({ type: 'message', room_id: roomId, ...message }) });
  }, { message, roomId: ROOM_ID });
}

test('access mode switch saves per server and shows a badge', async ({ page }) => {
  const state = await installHarness(page);
  await openRoom(page);
  await expect(page.getByTestId(`mcp-row-${ITEM_ID}`)).toBeVisible();
  await expect(page.getByTestId(`mcp-access-badge-${ITEM_ID}`)).toHaveCount(0);

  await page.getByTestId('room-mcp-show-all').click();
  const row = page.getByTestId(`mcp-modal-row-${ITEM_ID}`);
  await row.getByRole('button', { name: 'Agents…' }).click();
  const editor = row.getByTestId(`mcp-access-${ITEM_ID}`);
  await expect(editor).toContainText('Access mode');
  await expect(editor.getByTestId(`mcp-access-${ITEM_ID}-ask`)).toHaveAttribute('aria-checked', 'true');
  await expect(editor).toContainText('every question the server asks');

  await editor.getByTestId(`mcp-access-${ITEM_ID}-confirm`).click();
  await expect(editor.getByTestId(`mcp-access-${ITEM_ID}-confirm`)).toHaveAttribute('aria-checked', 'true');
  await expect(editor).toContainText('does not mark as read-only');
  expect(state.accessPuts).toEqual([{ mode: 'confirm' }]);
  await expect(row.getByTestId(`mcp-access-badge-${ITEM_ID}`)).toContainText('Confirm');

  await editor.getByTestId(`mcp-access-${ITEM_ID}-trusted`).click();
  await expect(row.getByTestId(`mcp-access-badge-${ITEM_ID}`)).toContainText('Trusted');
  // Clicking the active mode sends nothing.
  await editor.getByTestId(`mcp-access-${ITEM_ID}-trusted`).click();
  expect(state.accessPuts).toEqual([{ mode: 'confirm' }, { mode: 'trusted' }]);
});

test('a mode change in another tab refreshes the panel', async ({ page }) => {
  const state = await installHarness(page);
  await openRoom(page);
  await expect(page.getByTestId(`mcp-row-${ITEM_ID}`)).toBeVisible();
  state.mode = 'trusted';
  await pushFrame(page, {
    id: 'mode-changed', event_type: 'ROOM_MCP_ACCESS_CHANGED', sender_type: 'system', timestamp: naiveUtcNow(),
    content: 'MCP trading-mcp: access mode Ask → Trusted', metadata: { installed_item_id: ITEM_ID, mode: 'trusted', previous_mode: 'ask', decided_by: 'approval_card' },
  });
  await expect(page.getByTestId(`mcp-access-badge-${ITEM_ID}`)).toContainText('Trusted');
  await expect(page.getByTestId('system-event-room_mcp_access_changed')).toBeVisible();
});

test('elicitation card validates the form and sends typed content', async ({ page }) => {
  const state = await installHarness(page, { history: [elicitationCard()] });
  await openRoom(page);
  const card = page.getByTestId('mcp-elicitation-card');
  await expect(card).toContainText('An MCP server asks a question');
  await expect(card).toContainText("'trading-mcp'");
  await expect(card).toContainText("'open_position'");
  await expect(card.getByTestId('mcp-elicitation-message')).toHaveText('Confirm the order');
  await expect(card.getByTestId('mcp-field-side')).toHaveValue('0'); // default "long"

  // Required number missing → no request.
  await card.getByTestId('mcp-elicitation-accept').click();
  await expect(card).toContainText('Fill in "Position size".');
  expect(state.answers).toHaveLength(0);

  await card.getByTestId('mcp-field-size').fill('0,5');
  await card.getByTestId('mcp-field-reduce_only').check();
  await card.getByTestId('mcp-elicitation-accept').click();
  await expect(card.getByTestId('mcp-elicitation-status')).toContainText('Answer sent');
  expect(state.answers).toEqual([{
    path: `/api/v1/rooms/${ROOM_ID}/questions/${QUESTION_ID}/answer`,
    body: { selected_options: ['Accept'], free_text: null, content: { size: 0.5, side: 'long', reduce_only: true } },
  }]);

  // The audit event closes the card in place and adds no line of its own.
  await pushFrame(page, decision({ action: 'accept', answer: { size: 0.5, side: 'long', reduce_only: true } }));
  await expect(card.getByTestId('mcp-elicitation-status')).toContainText('Accepted by you');
  await expect(card.getByTestId('mcp-elicitation-status')).toContainText('size: 0.5');
  await expect(page.getByTestId('system-event-mcp_access_decision')).toHaveCount(0);
});

test('decline sends no content; a 422 keeps the card open', async ({ page }) => {
  const state = await installHarness(page, { history: [elicitationCard()], answerStatus: 422, answerDetail: 'The answer does not fit the form: field size does not match its type' });
  await openRoom(page);
  const card = page.getByTestId('mcp-elicitation-card');
  await card.getByTestId('mcp-field-size').fill('1');
  await card.getByTestId('mcp-elicitation-accept').click();
  await expect(card.getByTestId('mcp-elicitation-error')).toContainText('does not fit the form');
  await expect(card.getByTestId('mcp-elicitation-accept')).toBeVisible();

  await card.getByTestId('mcp-elicitation-decline').click();
  expect(state.answers.at(-1)?.body).toEqual({ selected_options: ['Decline'], free_text: null });
});

test('history restores card statuses from decision events', async ({ page }) => {
  await installHarness(page, {
    history: [
      elicitationCard(),
      decision({ action: 'cancel', decidedBy: 'timeout' }),
      confirmCard(),
      decision({ id: 'pre', questionId: CONFIRM_QUESTION_ID, stage: 'pre_call', action: 'allow_all', tool: 'set_leverage' }),
      // A decision without a card (trusted auto-accept) stays a history line.
      decision({ id: 'auto', questionId: null, action: 'accept', decidedBy: 'auto', tool: 'set_margin_mode' }),
    ],
  });
  await openRoom(page);
  await expect(page.getByTestId('mcp-elicitation-status')).toContainText('Nobody answered in time');
  await expect(page.getByTestId('mcp-elicitation-accept')).toHaveCount(0);
  await expect(page.getByTestId('mcp-confirm-status')).toContainText('switched to Trusted');
  await expect(page.getByRole('button', { name: 'Allow All' })).toHaveCount(0);
  await expect(page.getByTestId('system-event-mcp_access_decision')).toHaveCount(1);
  await expect(page.getByTestId('system-event-mcp_access_decision')).toContainText('set_margin_mode');
});

test('a live decision closes the Confirm card', async ({ page }) => {
  await installHarness(page, { history: [confirmCard()] });
  await openRoom(page);
  await expect(page.getByRole('button', { name: 'Allow All' })).toBeVisible();
  await pushFrame(page, decision({ id: 'deny', questionId: CONFIRM_QUESTION_ID, stage: 'pre_call', action: 'deny', tool: 'set_leverage' }));
  await expect(page.getByTestId('mcp-confirm-status')).toHaveText('Denied');
  await expect(page.getByRole('button', { name: 'Allow All' })).toHaveCount(0);
});

test('a confirmation-only question shows no fields', async ({ page }) => {
  const state = await installHarness(page, { history: [elicitationCard({ schema: { type: 'object', properties: {} } })] });
  await openRoom(page);
  const card = page.getByTestId('mcp-elicitation-card');
  await expect(card).toContainText('confirmation only');
  await card.getByTestId('mcp-elicitation-accept').click();
  expect(state.answers.at(-1)?.body).toEqual({ selected_options: ['Accept'], free_text: null, content: {} });
});
