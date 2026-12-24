// @ts-check
// propose_task card (internal design notes, E3).
import { test, expect } from '@playwright/test';

const ROOM_ID = '11111111-1111-4111-8111-111111111111';
const SESSION_ID = '22222222-2222-4222-8222-222222222222';
const PROPOSAL_ID = '33333333-3333-4333-8333-333333333333';
const REVISION_ID = '44444444-4444-4444-8444-444444444444';
const AGENT_ID = '55555555-5555-4555-8555-555555555555';
const TASK_ID = '66666666-6666-4666-8666-666666666666';

const room = { id: ROOM_ID, name: 'Direct bugfix', type: 'direct', room_type: 'direct', state: 'active' };

function proposedMessage({ id = 'proposal-message', proposalId = PROPOSAL_ID, revision = 1, replaces = null, title } = {}) {
  return {
    id,
    event_type: 'TASK_PROPOSED',
    content: `[Task proposed: ${title || 'Fix: login drops the session after token refresh'}]`,
    sender_type: 'agent',
    sender_id: AGENT_ID,
    nickname: 'backend-dev',
    timestamp: '2026-12-16T10:00:00Z',
    metadata: {
      kind: 'task_proposal',
      session_id: SESSION_ID,
      proposal_id: proposalId,
      revision,
      status: 'pending',
      mode: 'direct',
      spec: {
        title: title || 'Fix: login drops the session after token refresh',
        problem: 'The refresh handler clears the cookie before the new token is stored.',
        context: 'See `auth/refresh.py`, reproduced with a 1-minute token TTL.',
        acceptance_criteria: ['The session survives a refresh', 'A regression test covers it'],
      },
      proposed_by_agent_id: AGENT_ID,
      assignee_agent_id: AGENT_ID,
      assignee_nickname: 'backend-dev',
      replaces_proposal_id: replaces,
      created_at: '2026-12-16T10:00:00Z',
    },
  };
}

function decidedMessage(status, extra = {}) {
  return {
    id: `decided-${status}`,
    event_type: 'TASK_PROPOSAL_DECIDED',
    content: `[Task proposal ${status}: Fix]`,
    sender_type: 'system',
    timestamp: '2026-12-16T10:05:00Z',
    task_id: status === 'approved' ? TASK_ID : null,
    metadata: {
      kind: 'task_proposal_decision',
      session_id: SESSION_ID,
      proposal_id: PROPOSAL_ID,
      status,
      task_id: status === 'approved' ? TASK_ID : null,
      dispatch_error: null,
      ...extra,
    },
  };
}

async function installHarness(page, { history, approveResponse } = {}) {
  const state = { history: history || [proposedMessage()], calls: { approve: 0, reject: 0, edit: [] } };

  await page.addInitScript(() => {
    window.__proposalSockets = [];
    class ProposalSocket {
      static CONNECTING = 0;
      static OPEN = 1;
      static CLOSED = 3;
      constructor() {
        this.readyState = ProposalSocket.OPEN;
        window.__proposalSockets.push(this);
        setTimeout(() => this.onopen?.(), 0);
      }
      send() {}
      close() { this.readyState = ProposalSocket.CLOSED; this.onclose?.(); }
    }
    window.WebSocket = ProposalSocket;
  });

  const base = `/api/v1/chat/sessions/${SESSION_ID}/task_proposals/${PROPOSAL_ID}`;
  await page.route('**/api/v1/**', async route => {
    const request = route.request();
    const path = new URL(request.url()).pathname;
    const method = request.method();
    if (method === 'GET' && path === '/api/v1/rooms/') {
      await route.fulfill({ json: [room] });
    } else if (method === 'GET' && path === '/api/v1/users/me') {
      await route.fulfill({ json: { id: 'user-1', full_name: 'QA' } });
    } else if (method === 'GET' && path === `/api/v1/rooms/${ROOM_ID}/members`) {
      await route.fulfill({ json: { agents: [{ id: AGENT_ID, name: 'backend-dev' }], users: [] } });
    } else if (method === 'GET' && path === `/api/v1/rooms/${ROOM_ID}/messages`) {
      await route.fulfill({ json: state.history });
    } else if (method === 'POST' && path === `/api/v1/rooms/${ROOM_ID}/open`) {
      await route.fulfill({ json: { room, workspace: { status: 'running' } } });
    } else if (method === 'GET' && path === `/api/v1/rooms/${ROOM_ID}/workspace`) {
      await route.fulfill({ json: { status: 'running' } });
    } else if (method === 'POST' && path === `${base}/approve`) {
      state.calls.approve += 1;
      await route.fulfill({
        json: approveResponse || {
          status: 'approved', proposal_id: PROPOSAL_ID, task_id: TASK_ID,
          dispatch: 'scheduled', dispatch_error: null, idempotent: false,
        },
      });
    } else if (method === 'POST' && path === `${base}/reject`) {
      state.calls.reject += 1;
      await route.fulfill({ json: { status: 'rejected', proposal_id: PROPOSAL_ID, idempotent: false } });
    } else if (method === 'POST' && path === `${base}/edit`) {
      state.calls.edit.push(request.postDataJSON());
      await route.fulfill({ status: 202, json: { status: 'requested', proposal_id: PROPOSAL_ID } });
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

async function pushFrame(page, message) {
  await page.evaluate(({ message, roomId }) => {
    const socket = window.__proposalSockets.at(-1);
    socket?.onmessage?.({ data: JSON.stringify({ type: 'message', room_id: roomId, ...message }) });
  }, { message, roomId: ROOM_ID });
}

test('card shows the spec, sends a revision, then approves once', async ({ page }) => {
  const state = await installHarness(page);
  await openRoom(page);

  const card = page.locator(`[data-testid="task-proposal-card"][data-proposal-id="${PROPOSAL_ID}"]`);
  await expect(card).toBeVisible();
  await expect(card).toContainText('Fix: login drops the session after token refresh');
  await expect(card).toContainText('clears the cookie');
  await expect(card).toContainText('The session survives a refresh');
  await expect(card).toContainText('@backend-dev');
  await expect(card).toContainText('does not see this dialogue');

  // Context is folded by default.
  await expect(card.getByTestId('task-proposal-context')).toHaveCount(0);
  await card.getByTestId('task-proposal-context-toggle').click();
  await expect(card.getByTestId('task-proposal-context')).toContainText('auth/refresh.py');

  // Revise: the text goes to the edit endpoint; the card stays pending.
  await card.getByTestId('task-proposal-revise').click();
  await card.getByTestId('task-proposal-revision-input').fill('Also cover the logout path');
  await card.getByTestId('task-proposal-revision-send').click();
  await expect(card.getByTestId('task-proposal-revision-sent')).toBeVisible();
  expect(state.calls.edit).toEqual([{ text: 'Also cover the logout path' }]);
  await expect(card.getByTestId('task-proposal-approve')).toBeVisible();

  await card.getByTestId('task-proposal-approve').dblclick();
  await expect(card.getByTestId('task-proposal-approved')).toContainText('the task is created');
  await expect(card.getByTestId('task-proposal-approve')).toHaveCount(0);
  expect(state.calls.approve).toBe(1);

  // The socket echo of the decision adds no second line.
  await pushFrame(page, decidedMessage('approved', { dispatch: 'scheduled' }));
  await expect(page.getByTestId('task-proposal-card')).toHaveCount(1);
  await expect(page.getByText('[Task proposal approved: Fix]')).toHaveCount(0);

  // "Open the board" switches the room tab: the chat pane is hidden.
  await card.getByTestId('task-proposal-open-board').click();
  await expect(card).toBeHidden();

  // History restores the decided status from the event.
  state.history = [proposedMessage(), decidedMessage('approved', { dispatch: 'scheduled' })];
  await page.reload();
  await page.getByRole('button', { name: room.name }).click();
  await expect(page.getByTestId('task-proposal-card')).toHaveAttribute('data-status', 'approved');
  await expect(page.getByTestId('task-proposal-approve')).toHaveCount(0);
});

test('a new revision supersedes the old card', async ({ page }) => {
  await installHarness(page);
  await openRoom(page);
  const first = page.locator(`[data-testid="task-proposal-card"][data-proposal-id="${PROPOSAL_ID}"]`);
  await expect(first).toBeVisible();

  await pushFrame(page, proposedMessage({ id: 'rev-2', proposalId: REVISION_ID, revision: 2, replaces: PROPOSAL_ID }));
  const second = page.locator(`[data-testid="task-proposal-card"][data-proposal-id="${REVISION_ID}"]`);
  await expect(second).toContainText('revision 2');
  await expect(first).toHaveAttribute('data-status', 'superseded');
  await expect(first.getByTestId('task-proposal-approve')).toHaveCount(0);
  await expect(second.getByTestId('task-proposal-approve')).toBeVisible();
});

test('approve reports a task created but not started', async ({ page }) => {
  await installHarness(page, {
    approveResponse: {
      status: 'approved', proposal_id: PROPOSAL_ID, task_id: TASK_ID,
      dispatch: 'not_scheduled', dispatch_error: 'no_chat_master', idempotent: false,
    },
  });
  await openRoom(page);
  const card = page.getByTestId('task-proposal-card');
  await card.getByTestId('task-proposal-approve').click();
  await expect(card.getByTestId('task-proposal-approved')).toContainText('not started: no_chat_master');
});

test('reject greys the card out; history marks a replaced revision', async ({ page }) => {
  const state = await installHarness(page);
  await openRoom(page);
  const card = page.getByTestId('task-proposal-card');
  await card.getByTestId('task-proposal-reject').click();
  await expect(card.getByTestId('task-proposal-rejected')).toBeVisible();
  expect(state.calls.reject).toBe(1);

  state.history = [
    proposedMessage(),
    proposedMessage({ id: 'rev-2', proposalId: REVISION_ID, revision: 2, replaces: PROPOSAL_ID }),
  ];
  await page.reload();
  await page.getByRole('button', { name: room.name }).click();
  await expect(page.locator(`[data-proposal-id="${PROPOSAL_ID}"]`)).toHaveAttribute('data-status', 'superseded');
  await expect(page.locator(`[data-proposal-id="${REVISION_ID}"]`)).toHaveAttribute('data-status', 'pending');
});
