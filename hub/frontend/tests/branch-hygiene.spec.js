// @ts-check
// internal design notes E8 — the Git panel surfaces of the
// branch hygiene stages: "base deleted" (E1), the goal divergence review (E3),
// "Clean up merged" (E4), checks failing on the merge result (E6), "Repair
// branches" and its chat card (E7), and the honest merge summary (E8).
import { test, expect } from '@playwright/test';

const ROOM_ID = '77777777-7777-4777-8777-777777777777';
const TASK_A = 'aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa';
const TASK_B = 'bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb';
const TASK_C = 'cccccccc-cccc-4ccc-8ccc-cccccccccccc';
const GOAL_ID = 'dddddddd-dddd-4ddd-8ddd-dddddddddddd';

const room = {
  id: ROOM_ID,
  name: 'Hygiene room',
  type: 'group',
  room_type: 'group',
  state: 'active',
  git_config: { working_branch: 'dev', promote_policy: 'manual' },
};

function node(name, kind, extra = {}) {
  return {
    name, kind, base: 'dev', merged: false, ahead: 1, behind: 0,
    entity: null, ci_status: null, risk: null, action: 'none', children: [], ...extra,
  };
}

function gitState(children, { devAhead = 3 } = {}) {
  return {
    connection: { repo_url: null },
    flow: { working_branch: 'dev', release_branch: 'main', promote_policy: 'manual' },
    branches: [{
      name: 'main', kind: 'main', base: null, merged: null, ahead: null, behind: null,
      entity: null, action: 'none',
      children: [{
        name: 'dev', kind: 'dev', base: 'main', merged: false, ahead: devAhead, behind: 0,
        entity: null, action: 'promote', children,
      }],
    }],
    gates: [],
  };
}

const task = (id, title, state = 'completed') => ({ type: 'task', id, title, state });

async function installHarness(page, { branches = [], history = [], cleanupPlan = null, repair = null } = {}) {
  const seen = { divergenceReviews: [], cleanupBodies: [], repairCalls: 0 };

  await page.addInitScript(() => {
    class S {
      static OPEN = 1; static CLOSED = 3;
      constructor() { this.readyState = 1; setTimeout(() => this.onopen?.(), 0); }
      send() {} close() { this.readyState = 3; this.onclose?.(); }
    }
    window.WebSocket = S;
    localStorage.setItem('token', 'test-token');
  });

  await page.route('**/api/v1/**', async route => {
    const request = route.request();
    const path = new URL(request.url()).pathname;
    const method = request.method();
    const base = `/api/v1/rooms/${ROOM_ID}`;

    if (method === 'GET' && path === '/api/v1/agents/') return route.fulfill({ json: [] });
    if (method === 'GET' && path === '/api/v1/rooms/') return route.fulfill({ json: [room] });
    if (method === 'GET' && path === '/api/v1/users/me') return route.fulfill({ json: { id: 'user-1', full_name: 'QA' } });
    if (method === 'GET' && path === `${base}/members`) return route.fulfill({ json: { agents: [], users: [] } });
    if (method === 'GET' && path === `${base}/messages`) return route.fulfill({ json: history });
    if (method === 'POST' && path === `${base}/open`) return route.fulfill({ json: { room, workspace: { status: 'running' } } });
    if (method === 'GET' && path === `${base}/workspace`) return route.fulfill({ json: { status: 'running' } });
    if (method === 'GET' && path === `${base}/git/state`) return route.fulfill({ json: gitState(branches) });

    const dm = path.match(new RegExp(`^${base}/(tasks|goals)/([^/]+)/divergence-review$`));
    if (dm && method === 'POST') {
      seen.divergenceReviews.push(`${dm[1]}/${dm[2]}`);
      return route.fulfill({ status: 202, json: { status: 'reviewing' } });
    }
    if (method === 'POST' && path === `${base}/git/cleanup`) {
      const body = JSON.parse(request.postData() || '{}');
      seen.cleanupBodies.push(body);
      if (body.dry_run) return route.fulfill({ json: { ok: true, dry_run: true, working_branch: 'dev', ...cleanupPlan } });
      return route.fulfill({ json: { ok: true, dry_run: false, deleted: body.names || [], kept: [], backup_refs: {} } });
    }
    if (method === 'POST' && path === `${base}/git/repair`) {
      seen.repairCalls += 1;
      return route.fulfill({ json: repair });
    }
    return route.fulfill({ json: [] });
  });

  return seen;
}

async function openRoom(page) {
  await page.goto('/');
  await page.getByRole('button', { name: room.name }).click();
}

const row = (page, text) => page.getByTestId('git-branch-row').filter({ hasText: text }).first();

test('the working branch starts expanded and the summary counts unmerged branches', async ({ page }) => {
  await installHarness(page, {
    branches: [
      node(`task/${TASK_A}`, 'task', { entity: task(TASK_A, 'Rename the config file', 'waiting_review'),
        diverged: true, divergence_state: 'detected', divergence_kind: 'conflict', action: 'merge' }),
      node(`task/${TASK_B}`, 'task', { entity: task(TASK_B, 'Notes'), action: 'merge' }),
      node(`task/${TASK_C}`, 'task', { entity: task(TASK_C, 'Old work'), merged: true, ahead: 0 }),
    ],
  });
  await openRoom(page);

  // Visible without touching the tree: dev is open in a room seen for the first time.
  await expect(row(page, 'Rename the config file')).toBeVisible();
  await expect(row(page, 'Notes')).toBeVisible();
  await expect(page.getByTestId('git-merge-summary')).toHaveText(
    '2 branch(es) not merged yet, 1 need a divergence review. dev has 3 commit(s) to merge into main.',
  );
});

test('the summary says everything is merged only when it is', async ({ page }) => {
  await installHarness(page, {
    branches: [node(`task/${TASK_C}`, 'task', { entity: task(TASK_C, 'Old work'), merged: true, ahead: 0 })],
  });
  await openRoom(page);
  await expect(page.getByTestId('git-merge-summary')).toHaveText(
    'Everything is merged. dev has 3 commit(s) to merge into main.',
  );
});

test('a branch whose base is gone is marked "base deleted" (E1)', async ({ page }) => {
  await installHarness(page, {
    branches: [node(`task/${TASK_A}`, 'task', {
      entity: task(TASK_A, 'Orphan work'), base: 'goal/gone', base_missing: true,
      ahead: null, behind: null, action: 'merge',
    })],
  });
  await openRoom(page);
  await expect(row(page, 'Orphan work').getByTestId('git-base-missing')).toHaveText('base deleted');
});

test('a diverged goal branch opens the goal divergence review (E3)', async ({ page }) => {
  const seen = await installHarness(page, {
    branches: [node(`goal/${GOAL_ID}-deploy`, 'goal', {
      entity: { type: 'goal', id: GOAL_ID, title: 'Deploy settings', state: 'completed' },
      ahead: 2, behind: 6, diverged: true, divergence_state: 'detected', divergence_kind: 'conflict',
      action: 'merge',
    })],
  });
  await openRoom(page);

  const goalRow = row(page, 'Deploy settings');
  await expect(goalRow.getByTestId('git-branch-merge')).toHaveCount(0);
  await goalRow.getByTestId('git-divergence-review').click();
  await expect.poll(() => seen.divergenceReviews).toEqual([`goals/${GOAL_ID}`]);
});

test('checks failing on the merge result are said under the branch (E6)', async ({ page }) => {
  await installHarness(page, {
    branches: [node(`task/${TASK_A}`, 'task', {
      entity: task(TASK_A, 'Secret store token', 'waiting_review'), ahead: 1, behind: 14,
      diverged: true, divergence_state: 'detected', divergence_kind: 'checks_failed', action: 'merge',
    })],
  });
  await openRoom(page);
  await expect(page.getByText(/the checks fail on the result — nothing was merged/)).toBeVisible();
  await expect(row(page, 'Secret store token').getByTestId('git-divergence-review')).toBeVisible();
});

test('"Clean up merged" lists the branches, asks, then deletes only those (E4)', async ({ page }) => {
  const seen = await installHarness(page, {
    branches: [
      node(`task/${TASK_A}`, 'task', { entity: task(TASK_A, 'Install notes'), merged: true, ahead: 0 }),
      node(`task/${TASK_B}`, 'task', { entity: task(TASK_B, 'Waiting one', 'waiting_review'), merged: true, ahead: 0 }),
    ],
    cleanupPlan: {
      candidates: [{ name: `task/${TASK_A}`, kind: 'task', title: 'Install notes', merged_into: 'dev' }],
      skipped: [{ name: `task/${TASK_B}`, kind: 'task', title: 'Waiting one', reason: 'its task is waiting_review' }],
    },
  });
  await openRoom(page);

  let dialogText = '';
  page.once('dialog', d => { dialogText = d.message(); d.accept(); });
  await page.getByTestId('git-cleanup-merged').click();

  await expect(page.getByTestId('git-cleanup-result')).toHaveText('Deleted 1 branch(es).');
  expect(dialogText).toContain('Delete 1 merged branch(es)?');
  expect(dialogText).toContain(`Install notes (task/${TASK_A}) — in dev`);
  expect(dialogText).toContain('Waiting one');
  expect(dialogText).toContain('its task is waiting_review');
  expect(seen.cleanupBodies).toEqual([{ dry_run: true }, { dry_run: false, names: [`task/${TASK_A}`] }]);
});

test('declining the cleanup deletes nothing (E4)', async ({ page }) => {
  const seen = await installHarness(page, {
    branches: [node(`task/${TASK_A}`, 'task', { entity: task(TASK_A, 'Install notes'), merged: true, ahead: 0 })],
    cleanupPlan: { candidates: [{ name: `task/${TASK_A}`, kind: 'task', merged_into: 'dev' }], skipped: [] },
  });
  await openRoom(page);
  page.once('dialog', d => d.dismiss());
  await page.getByTestId('git-cleanup-merged').click();
  await expect.poll(() => seen.cleanupBodies.length).toBe(1);
  await page.waitForTimeout(300);
  expect(seen.cleanupBodies).toEqual([{ dry_run: true }]);
});

test('"Repair branches" reports in the panel (E7)', async ({ page }) => {
  const seen = await installHarness(page, {
    repair: {
      ok: true, dry_run: false, working_branch: 'dev', fixed: [], cleanup: { candidates: [], skipped: [] },
      needs_review: [], warnings: [], summary: 'Branch repair: 1 record(s) fixed.',
    },
  });
  await openRoom(page);
  await page.getByTestId('git-repair-branches').click();
  await expect(page.getByTestId('git-repair-result')).toHaveText(
    'Branch repair: 1 record(s) fixed. The report is in the chat.',
  );
  expect(seen.repairCalls).toBe(1);
});

test('the BRANCHES_REPAIRED card lists every section and deletes the merged branches (E7)', async ({ page }) => {
  const card = {
    id: 'repair-1',
    event_type: 'BRANCHES_REPAIRED',
    content: 'Branch repair: 1 record(s) fixed, 1 merged branch(es) can be deleted, 1 branch(es) need a review.',
    sender_type: 'system',
    timestamp: '2026-12-12T10:00:00Z',
    metadata: {
      working_branch: 'dev',
      fixed: [{ what: 'goal_branch_cleared', subject: 'goal', id: GOAL_ID, title: 'GitLab token',
        name: 'goal/x-gitlab-token', detail: 'goal branch no longer exists — the record is cleared' }],
      cleanup: {
        candidates: [{ name: `task/${TASK_A}`, kind: 'task', title: 'Document GITLAB_TOKEN', merged_into: 'dev' }],
        skipped: [],
      },
      needs_review: [{ name: `task/${TASK_B}`, kind: 'task', title: 'Rename the config file',
        reason: 'diverged from dev — open the Divergence review on the branch' }],
      warnings: [],
    },
  };
  const seen = await installHarness(page, { history: [card] });
  await openRoom(page);

  const el = page.getByTestId('branch-repair-card');
  await expect(el.getByTestId('branch-repair-fixed')).toContainText('GitLab token');
  await expect(el.getByTestId('branch-repair-candidates')).toContainText('Document GITLAB_TOKEN');
  await expect(el.getByTestId('branch-repair-review')).toContainText('Rename the config file');

  page.once('dialog', d => d.accept());
  await el.getByTestId('branch-repair-delete').click();
  await expect(el.getByTestId('branch-repair-cleanup-result')).toHaveText('Deleted 1 branch(es).');
  expect(seen.cleanupBodies).toEqual([{ dry_run: false, names: [`task/${TASK_A}`] }]);
});

test('a cancelled pipeline run shows its status and merges from the panel', async ({ page }) => {
  const RUN_ID = 'eeeeeeee-eeee-4eee-8eee-eeeeeeeeeeee';
  await installHarness(page, {
    branches: [
      node('pipeline/daily-1a2b3c4d', 'pipeline', { action: 'merge', can_delete: true,
        entity: { type: 'pipeline_run', id: RUN_ID, title: '', state: 'cancelled' } }),
      node('pipeline/daily-5e6f7a8b', 'pipeline', { can_delete: false,
        entity: { type: 'pipeline_run', id: TASK_A, title: '', state: 'running' } }),
    ],
  });
  const calls = [];
  await page.route(`**/api/v1/rooms/${ROOM_ID}/pipeline-runs/*/merge-branch`, route => {
    calls.push(new URL(route.request().url()).pathname);
    return route.fulfill({ status: 409, json: { detail: { code: 'conflict', message: 'conflicts with dev — nothing was merged' } } });
  });
  await openRoom(page);

  const cancelled = row(page, 'daily-1a2b3c4d');
  await expect(cancelled.getByTestId('git-pipeline-status')).toHaveText('cancelled');
  await cancelled.hover();
  await cancelled.getByTestId('git-branch-merge').click();
  await expect(page.getByText('conflicts with dev — nothing was merged')).toBeVisible();
  expect(calls).toEqual([`/api/v1/rooms/${ROOM_ID}/pipeline-runs/${RUN_ID}/merge-branch`]);

  const running = row(page, 'daily-5e6f7a8b');
  await expect(running.getByTestId('git-pipeline-status')).toHaveText('running');
  await expect(running.getByTestId('git-branch-merge')).toHaveCount(0);
  await expect(running.getByTestId('git-branch-delete')).toHaveCount(0);
});
