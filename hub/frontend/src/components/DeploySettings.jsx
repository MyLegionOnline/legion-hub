import { useCallback, useEffect, useState } from 'react';
import { Rocket, AlertTriangle, Info, XCircle, Save, ArrowRight } from 'lucide-react';

/*
 * internal design notes E2 — the "Deploy" card of the repository modal.
 *
 * Top: how this room deploys, computed by the Hub (GET /rooms/{id}/deploy-profile),
 * with what is missing and where to fix it. Bottom: the settings a person
 * writes, each with a line on why it exists. The hook URL is write-only: the
 * Hub shows it as `scheme://host/…`, because a hosting deploy hook carries its
 * credential in the URL.
 */

const MODE_LABELS = {
  external: 'Deployed outside Legion',
  ci_on_main: 'Deploys when main is promoted',
  vps_agent: 'An agent deploys over SSH',
  publish_only: 'A person deploys',
  none: 'Not set up',
};

const SEVERITY_STYLE = {
  block: { color: '#f87171', Icon: XCircle },
  warn: { color: '#fbbf24', Icon: AlertTriangle },
  info: { color: 'var(--text-muted)', Icon: Info },
};

// Where each missing item is fixed. `servers` opens the room's
// Secrets and variables → Servers; `mcp` scrolls to the sidebar's MCP list.
const FIX_TARGET = {
  no_server: 'servers',
  server_no_key: 'servers',
  server_no_host_key: 'servers',
  server_not_prepared: 'servers',
  server_no_repo_access: 'servers',
  no_vps_mcp: 'mcp',
  vps_mcp_no_agents: 'mcp',
  no_deployer_agent: 'mcp',
  deploy_tools_too_wide: 'mcp',
};

// eslint-disable-next-line react-refresh/only-export-components
export const OPEN_ROOM_SECRETS_EVENT = 'legion:open-room-secrets';
// eslint-disable-next-line react-refresh/only-export-components
export const ROOM_MCP_SECTION_ID = 'room-mcp-servers';

function Hint({ children }) {
  return <p className="text-[10px] leading-snug" style={{ color: 'var(--text-muted)' }}>{children}</p>;
}

export default function DeploySettings({ roomId, token, onClose }) {
  const [profile, setProfile] = useState(null);
  const [loadError, setLoadError] = useState(null);
  const [secretOptions, setSecretOptions] = useState([]);
  const [pushMain, setPushMain] = useState(false);
  const [hookUrl, setHookUrl] = useState('');
  const [removeHook, setRemoveHook] = useState(false);
  const [hookSecretId, setHookSecretId] = useState('');
  const [external, setExternal] = useState(false);
  const [notes, setNotes] = useState('');
  const [saving, setSaving] = useState(false);
  const [status, setStatus] = useState(null);

  const auth = { Authorization: `Bearer ${token}` };

  const loadProfile = useCallback(async () => {
    const res = await fetch(`/api/v1/rooms/${roomId}/deploy-profile`, { headers: { Authorization: `Bearer ${token}` } });
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    const data = await res.json();
    setProfile(data);
    const s = data.settings || {};
    setPushMain(Boolean(s.push_main));
    setExternal(Boolean(s.external));
    setNotes(s.notes || '');
    setHookUrl('');
    setRemoveHook(false);
    return data;
  }, [roomId, token]);

  useEffect(() => {
    let cancelled = false;
    loadProfile().catch(err => { if (!cancelled) setLoadError(err.message); });
    Promise.all([
      fetch('/api/v1/secrets', { headers: auth }).then(r => (r.ok ? r.json() : [])),
      fetch(`/api/v1/secrets/bindings?resource_type=room&resource_id=${roomId}`, { headers: auth }).then(r => (r.ok ? r.json() : [])),
    ]).then(([secrets, bindings]) => {
      if (cancelled) return;
      setSecretOptions((secrets || []).filter(s => s.state === 'active' && s.kind === 'git_webhook_secret'));
      const bound = (bindings || []).find(b => b.purpose === 'deploy_hook');
      if (bound) setHookSecretId(bound.secret_id);
    }).catch(() => { if (!cancelled) setSecretOptions([]); });
    return () => { cancelled = true; };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [roomId, token, loadProfile]);

  const fix = (code) => {
    const target = FIX_TARGET[code];
    if (target === 'servers') {
      window.dispatchEvent(new CustomEvent(OPEN_ROOM_SECRETS_EVENT, { detail: { roomId, section: 'servers' } }));
      onClose?.();
    } else if (target === 'mcp') {
      onClose?.();
      setTimeout(() => {
        document.getElementById(ROOM_MCP_SECTION_ID)?.scrollIntoView({ behavior: 'smooth', block: 'start' });
      }, 50);
    }
  };

  const save = async () => {
    setSaving(true);
    setStatus(null);
    try {
      let bindingId = null;
      if (hookSecretId) {
        const r = await fetch(`/api/v1/secrets/${hookSecretId}/bindings`, {
          method: 'POST',
          headers: { ...auth, 'Content-Type': 'application/json' },
          body: JSON.stringify({ resource_type: 'room', resource_id: roomId, purpose: 'deploy_hook' }),
        });
        if (!r.ok) throw new Error(`Unable to bind the hook signing secret (HTTP ${r.status})`);
        bindingId = (await r.json()).id;
      }
      const gitConfig = {
        deploy_push_main: pushMain,
        deploy_mode: external ? 'external' : 'auto',
        deploy_notes: notes.trim() || null,
        deploy_hook_secret_binding_id: bindingId,
      };
      // The stored URL never comes back to the browser: an empty field keeps it.
      if (removeHook) gitConfig.deploy_hook_url = null;
      else if (hookUrl.trim()) gitConfig.deploy_hook_url = hookUrl.trim();
      const res = await fetch(`/api/v1/rooms/${roomId}`, {
        method: 'PUT',
        headers: { ...auth, 'Content-Type': 'application/json' },
        body: JSON.stringify({ git_config: gitConfig }),
      });
      if (!res.ok) {
        const err = await res.json().catch(() => ({}));
        const detail = Array.isArray(err.detail) ? err.detail.map(d => d.msg).join('; ') : err.detail;
        throw new Error(detail || `Failed to save (HTTP ${res.status})`);
      }
      await loadProfile();
      setStatus({ type: 'ok', msg: 'Deploy settings saved.' });
    } catch (err) {
      setStatus({ type: 'err', msg: err.message || 'Failed to save.' });
    } finally {
      setSaving(false);
    }
  };

  const settings = profile?.settings || {};
  const storedHook = settings.hook_url_display;

  return (
    <div className="border-t pt-3 flex flex-col gap-3" style={{ borderColor: 'var(--border)' }} data-testid="deploy-settings">
      <div className="flex items-center gap-2">
        <Rocket size={13} style={{ color: 'var(--accent-light)' }} />
        <span className="text-xs font-semibold" style={{ color: 'var(--text-primary)' }}>Deploy</span>
      </div>

      {/* ── How this room deploys ── */}
      <div className="rounded-lg px-2.5 py-2 flex flex-col gap-1.5" style={{ background: 'var(--bg-hover)' }} data-testid="deploy-status">
        <div className="text-[10px]" style={{ color: 'var(--text-muted)' }}>How this room deploys</div>
        {loadError && <div className="text-[11px]" style={{ color: '#f87171' }}>Could not load the deploy profile ({loadError}).</div>}
        {!profile && !loadError && <div className="text-[11px]" style={{ color: 'var(--text-muted)' }}>Loading…</div>}
        {profile && (
          <>
            <div className="text-[12px] font-medium" style={{ color: 'var(--text-primary)' }} data-testid="deploy-mode" data-mode={profile.primary}>
              {MODE_LABELS[profile.primary] || profile.primary}
              {profile.recommended_deployer && profile.primary === 'vps_agent' && (
                <span className="font-normal" style={{ color: 'var(--text-secondary)' }}> · deploy tasks go to {profile.recommended_deployer}</span>
              )}
              {profile.recommended_deployer && profile.primary !== 'vps_agent' && profile.modes?.includes('vps_agent') && (
                <span className="font-normal" style={{ color: 'var(--text-secondary)' }}> · server changes over SSH: {profile.recommended_deployer}</span>
              )}
            </div>
            <Hint>{profile.plan_rule}</Hint>
            {profile.missing?.length > 0 && (
              <ul className="flex flex-col gap-1 mt-0.5" data-testid="deploy-missing">
                {profile.missing.map((m, i) => {
                  const { color, Icon } = SEVERITY_STYLE[m.severity] || SEVERITY_STYLE.info;
                  return (
                    <li key={`${m.code}-${m.server || ''}-${i}`} className="flex items-start gap-1.5 text-[10px]" data-code={m.code}>
                      <Icon size={11} className="flex-shrink-0 mt-px" style={{ color }} />
                      <span className="flex-1" style={{ color: 'var(--text-secondary)' }}>{m.message}</span>
                      {FIX_TARGET[m.code] && (
                        <button
                          onClick={() => fix(m.code)}
                          className="flex items-center gap-0.5 flex-shrink-0 hover:underline"
                          style={{ color: 'var(--accent-light)' }}
                        >
                          Fix <ArrowRight size={10} />
                        </button>
                      )}
                    </li>
                  );
                })}
              </ul>
            )}
          </>
        )}
      </div>

      {/* ── Settings ── */}
      <label className="flex items-start gap-2 cursor-pointer select-none">
        <input type="checkbox" className="h-3 w-3 mt-0.5" checked={pushMain} onChange={e => setPushMain(e.target.checked)} data-testid="deploy-push-main" />
        <span className="flex flex-col gap-0.5">
          <span className="text-[11px]" style={{ color: 'var(--text-primary)' }}>Push <code>main</code> to the repository after each approved promotion</span>
          <Hint>
            Turn this on if your repository runs a pipeline on push to <code>main</code> (GitHub Actions, GitLab CI).
            Legion pushes, your pipeline deploys. Without it, <code>main</code> stays inside the room until you press Push to Git.
          </Hint>
        </span>
      </label>

      <div className="flex flex-col gap-1">
        <label className="text-[10px]" style={{ color: 'var(--text-muted)' }}>Deploy hook URL</label>
        {storedHook && !removeHook && (
          <div className="flex items-center gap-2 text-[10px]" style={{ color: 'var(--text-secondary)' }}>
            <span>Set: <code>{storedHook}</code></span>
            <button className="hover:underline" style={{ color: '#f87171' }} onClick={() => setRemoveHook(true)}>Remove</button>
          </div>
        )}
        {removeHook && (
          <div className="flex items-center gap-2 text-[10px]" style={{ color: '#f87171' }}>
            <span>The hook will be removed on save.</span>
            <button className="hover:underline" style={{ color: 'var(--accent-light)' }} onClick={() => setRemoveHook(false)}>Keep it</button>
          </div>
        )}
        {!removeHook && (
          <input
            className="input-field text-xs py-1.5 px-2 rounded-lg"
            placeholder={storedHook ? 'Paste a new URL to replace it' : 'https://…'}
            value={hookUrl}
            onChange={e => setHookUrl(e.target.value)}
            autoComplete="off"
            data-testid="deploy-hook-url"
          />
        )}
        <Hint>
          Called after each approved promotion to <code>main</code> with a signed JSON list of the promoted commits.
          Use it for a hosting deploy hook (Vercel, Render, Coolify) or your own endpoint on the server.
          The URL is kept like a secret: only its host is shown again.
        </Hint>
      </div>

      <div className="flex flex-col gap-1">
        <label className="text-[10px]" style={{ color: 'var(--text-muted)' }}>Hook signing secret</label>
        <select className="input-field text-xs py-1.5 px-2 rounded-lg" value={hookSecretId} onChange={e => setHookSecretId(e.target.value)}>
          <option value="">No signature</option>
          {secretOptions.map(s => <option key={s.id} value={s.id}>{s.label}</option>)}
        </select>
        <Hint>
          Sent as <code>X-Legion-Signature-256</code> (HMAC-SHA256 of the body). Your endpoint should reject requests
          whose signature does not match. Create it in Settings → Secrets as a webhook secret.
        </Hint>
      </div>

      <label className="flex items-start gap-2 cursor-pointer select-none">
        <input type="checkbox" className="h-3 w-3 mt-0.5" checked={external} onChange={e => setExternal(e.target.checked)} data-testid="deploy-external" />
        <span className="flex flex-col gap-0.5">
          <span className="text-[11px]" style={{ color: 'var(--text-primary)' }}>Deployment is done outside Legion</span>
          <Hint>
            For example, Netlify or Vercel build <code>main</code> on their own once it is in the repository.
            Agents will not plan or run deploys in this room. Describe below how it is done, so the plan ends at the right step.
          </Hint>
        </span>
      </label>

      <div className="flex flex-col gap-1">
        <label className="text-[10px]" style={{ color: 'var(--text-muted)' }}>How this project is deployed (optional)</label>
        <textarea
          className="input-field text-xs py-1.5 px-2 rounded-lg resize-y"
          rows={3}
          maxLength={1000}
          placeholder="e.g. Netlify builds main automatically"
          value={notes}
          onChange={e => setNotes(e.target.value)}
          data-testid="deploy-notes"
        />
        <Hint>
          Plain text the planner and agents read, e.g. “After release, the maintainer runs <code>make deploy</code>”.
          Never put passwords or keys here.
        </Hint>
      </div>

      <button
        onClick={save}
        disabled={saving || !profile}
        className="flex items-center justify-center gap-1.5 text-xs py-2 rounded-xl"
        style={{ background: 'var(--bg-hover)', color: 'var(--text-primary)', opacity: saving || !profile ? 0.6 : 1 }}
        data-testid="deploy-save"
      >
        <Save size={12} /> {saving ? 'Saving…' : 'Save deploy settings'}
      </button>

      {status && (
        <div
          className="text-[11px] px-3 py-2 rounded-lg"
          style={{
            background: status.type === 'ok' ? 'rgba(34,197,94,0.12)' : 'rgba(239,68,68,0.12)',
            color: status.type === 'ok' ? '#4ade80' : '#f87171',
          }}
          data-testid="deploy-status-msg"
        >
          {status.msg}
        </div>
      )}

      <Hint>
        Agents deploy to your own servers through the VPS Deploy (SSH) MCP. Set up servers in Secrets and variables → Servers,
        and choose which agents get the MCP in the room’s MCP servers list.
      </Hint>
    </div>
  );
}
