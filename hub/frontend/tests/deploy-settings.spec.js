// @ts-check
// internal design notes E2 — the "Deploy" card of the repository modal.
import { test, expect } from '@playwright/test';

const ROOM_ID = '77777777-7777-4777-8777-777777777777';
const HOOK_SECRET_ID = '88888888-8888-4888-8888-888888888888';
const HOOK_BINDING_ID = '99999999-9999-4999-8999-999999999999';

const room = {
  id: ROOM_ID,
  name: 'Deploy room',
  type: 'group',
  room_type: 'group',
  state: 'active',
  git_config: { repo_url: 'https://github.com/acme/site', branch: 'main', adopted_at: '2026-01-01T00:00:00Z' },
};

const gitState = {
  connection: { repo_url: 'https://github.com/acme/site', branch: 'main', adopted_at: '2026-01-01T00:00:00Z', ahead: 0, behind: 0 },
  flow: { working_branch: 'dev', release_branch: 'main', promote_policy: 'manual' },
  branches: [{ name: 'main', kind: 'main', base: null, children: [] }],
  gates: [],
};

const PUBLISH_ONLY = {
  primary: 'publish_only',
  modes: ['publish_only'],
  plan_rule: 'No agent can deploy in this Room. End the plan when the work is in main; a person pushes it and deploys.',
  deployers: [],
  recommended_deployer: null,
  missing: [],
  notes: null,
  repo_branch: 'main',
  servers: [],
  settings: { push_main: false, hook_url_display: null, hook_signed: false, external: false, notes: null },
};

const VPS_NOT_PREPARED = {
  ...PUBLISH_ONLY,
  primary: 'vps_agent',
  modes: ['vps_agent'],
  plan_rule: 'Give one deploy task to Kevin.',
  deployers: ['Kevin'],
  recommended_deployer: 'Kevin',
  missing: [{
    code: 'server_not_prepared', severity: 'warn', server: 'PROD',
    message: 'Server PROD has not been through the preparation wizard.',
  }],
  servers: [{ name: 'PROD', has_key: true, has_host_key: true, prepared: false, deploy_credential: 'none' }],
};

async function installHarness(page, { profile }) {
  const state = { profile, puts: [], bindings: [] };

  await page.addInitScript(() => {
    class S {
      static OPEN = 1; static CLOSED = 3;
      constructor() { this.readyState = 1; setTimeout(() => this.onopen?.(), 0); }
      send() {} close() { this.readyState = 3; this.onclose?.(); }
    }
    window.WebSocket = S;
  });

  await page.route('**/api/v1/**', async route => {
    const request = route.request();
    const path = new URL(request.url()).pathname;
    const method = request.method();

    if (method === 'GET' && path === '/api/v1/rooms/') return route.fulfill({ json: [room] });
    if (method === 'GET' && path === '/api/v1/users/me') return route.fulfill({ json: { id: 'user-1', full_name: 'QA' } });
    if (method === 'GET' && path === `/api/v1/rooms/${ROOM_ID}/members`) return route.fulfill({ json: { agents: [], users: [] } });
    if (method === 'POST' && path === `/api/v1/rooms/${ROOM_ID}/open`) return route.fulfill({ json: { room, workspace: { status: 'running' } } });
    if (method === 'GET' && path === `/api/v1/rooms/${ROOM_ID}/workspace`) return route.fulfill({ json: { status: 'running' } });
    if (method === 'GET' && path === `/api/v1/rooms/${ROOM_ID}/git/state`) return route.fulfill({ json: gitState });
    if (method === 'GET' && path === `/api/v1/rooms/${ROOM_ID}/deploy-profile`) return route.fulfill({ json: state.profile });
    if (method === 'GET' && path === '/api/v1/secrets') {
      return route.fulfill({ json: [{ id: HOOK_SECRET_ID, kind: 'git_webhook_secret', label: 'render-hook', state: 'active' }] });
    }
    if (method === 'POST' && path === `/api/v1/secrets/${HOOK_SECRET_ID}/bindings`) {
      state.bindings.push(JSON.parse(request.postData() || '{}'));
      return route.fulfill({ json: { id: HOOK_BINDING_ID, secret_id: HOOK_SECRET_ID, purpose: 'deploy_hook' } });
    }
    if (method === 'PUT' && path === `/api/v1/rooms/${ROOM_ID}`) {
      const body = JSON.parse(request.postData() || '{}');
      state.puts.push(body);
      const cfg = body.git_config || {};
      if (cfg.deploy_push_main || cfg.deploy_hook_url) {
        state.profile = {
          ...PUBLISH_ONLY,
          primary: 'ci_on_main',
          modes: ['ci_on_main'],
          plan_rule: 'The deploy starts by itself after the person approves the promotion to main.',
          settings: {
            push_main: Boolean(cfg.deploy_push_main),
            hook_url_display: cfg.deploy_hook_url ? 'https://api.render.com/…' : null,
            hook_signed: Boolean(cfg.deploy_hook_secret_binding_id),
            external: false,
            notes: cfg.deploy_notes || null,
          },
        };
      }
      return route.fulfill({ json: { ...room, git_config: { ...room.git_config, ...cfg } } });
    }
    return route.fulfill({ json: [] });
  });

  return state;
}

async function openDeployCard(page) {
  await page.addInitScript(() => localStorage.setItem('token', 'test-token'));
  await page.goto('/');
  await page.getByRole('button', { name: room.name }).click();
  await page.getByTitle('Repository settings').click();
  const card = page.getByTestId('deploy-settings');
  await expect(card).toBeVisible();
  return card;
}

test('turning on push to main makes the room deploy on promotion; the hook URL is write-only', async ({ page }) => {
  const state = await installHarness(page, { profile: PUBLISH_ONLY });
  const card = await openDeployCard(page);

  await expect(card.getByTestId('deploy-mode')).toHaveAttribute('data-mode', 'publish_only');
  await expect(card.getByTestId('deploy-mode')).toContainText('A person deploys');

  await card.getByTestId('deploy-push-main').check();
  await card.getByTestId('deploy-hook-url').fill('https://api.render.com/deploy/srv-1?key=k');
  await card.locator('select').selectOption(HOOK_SECRET_ID);
  await card.getByTestId('deploy-notes').fill('Render deploys main');
  await card.getByTestId('deploy-save').click();

  await expect(card.getByTestId('deploy-status-msg')).toContainText('Deploy settings saved.');
  await expect(card.getByTestId('deploy-mode')).toHaveAttribute('data-mode', 'ci_on_main');
  expect(state.bindings).toEqual([{ resource_type: 'room', resource_id: ROOM_ID, purpose: 'deploy_hook' }]);
  expect(state.puts.at(-1)).toEqual({ git_config: {
    deploy_push_main: true,
    deploy_mode: 'auto',
    deploy_notes: 'Render deploys main',
    deploy_hook_secret_binding_id: HOOK_BINDING_ID,
    deploy_hook_url: 'https://api.render.com/deploy/srv-1?key=k',
  } });

  // Only the host comes back, and an untouched field keeps the stored URL.
  await expect(card).toContainText('https://api.render.com/…');
  await expect(card.getByTestId('deploy-hook-url')).toHaveValue('');
  await card.getByTestId('deploy-save').click();
  await expect.poll(() => state.puts.length).toBe(2);
  expect(state.puts.at(-1).git_config).not.toHaveProperty('deploy_hook_url');
});

test('an unprepared server is listed and Fix opens Secrets and variables → Servers', async ({ page }) => {
  await installHarness(page, { profile: VPS_NOT_PREPARED });
  const card = await openDeployCard(page);

  await expect(card.getByTestId('deploy-mode')).toContainText('An agent deploys over SSH');
  await expect(card.getByTestId('deploy-mode')).toContainText('deploy tasks go to Kevin');
  const item = card.locator('[data-code="server_not_prepared"]');
  await expect(item).toContainText('preparation wizard');

  await item.getByRole('button', { name: /Fix/ }).click();
  await expect(page.getByTestId('deploy-settings')).toHaveCount(0);
  const servers = page.getByRole('button', { name: 'Servers', exact: true });
  await expect(servers).toBeVisible();
  // The active section is drawn in the accent colour, the others muted.
  const variables = page.getByRole('button', { name: 'Variables', exact: true });
  const [active, idle] = await Promise.all([
    servers.evaluate(el => getComputedStyle(el).color),
    variables.evaluate(el => getComputedStyle(el).color),
  ]);
  expect(active).not.toBe(idle);
});
