/* Pipeline webhooks (internal design notes E9, R20).
 *
 * A webhook trigger: an URL an outside system POSTs to, signed with a key the
 * Hub generates (shown once), a filter on the payload, a map from payload
 * paths to the run input and the path of the delivery id that makes repeated
 * deliveries harmless.
 */
import { useState } from 'react';
import { Copy, KeyRound, Pencil, Plus, Trash2, Webhook, X } from 'lucide-react';
import { pipelinesRequest, responseErrors } from '../api/pipelines';
import { pt } from '../lib/pipelinesI18n';
import { inputCls, inputStyle } from '../lib/pipelineUi';
import { FilterRows, InputMapRows } from './PipelineTriggerFields';
import { filterToRow, rowsToFilters, mapToRows, rowsToMap, filterText, mapText } from '../lib/triggerFields';

/** The full URL of a webhook from the path the API returns. */
function webhookUrl(path) {
  const base = import.meta.env.VITE_API_URL || window.location.origin;
  return `${base}${path}`;
}

function CopyButton({ text, label }) {
  const [done, setDone] = useState(false);
  return (
    <button type="button" aria-label={label} title={label}
      onClick={async () => { try { await navigator.clipboard.writeText(text); setDone(true); setTimeout(() => setDone(false), 1500); } catch { /* no clipboard */ } }}
      className="text-[10px] px-1.5 py-0.5 rounded inline-flex items-center gap-1"
      style={{ color: 'var(--text-secondary)', background: 'var(--bg-hover)' }}>
      <Copy size={10} /> {done ? pt('webhookCopied') : pt('webhookCopy')}
    </button>
  );
}

/** The key, once: after creating the webhook or rotating its key. */
export function WebhookSecret({ trigger, secret, onClose }) {
  const url = webhookUrl(trigger.path);
  return (
    <div className="rounded-lg p-3 flex flex-col gap-2 text-xs" data-testid="pipeline-webhook-secret"
      style={{ border: '1px solid #f59e0b', background: 'var(--bg-panel)' }}>
      <div className="flex items-center gap-2">
        <KeyRound size={12} style={{ color: '#f59e0b' }} />
        <span className="font-semibold flex-1" style={{ color: 'var(--text-primary)' }}>{pt('webhookSecretTitle')}</span>
        <button type="button" aria-label={pt('close')} onClick={onClose} style={{ color: 'var(--text-muted)' }}><X size={12} /></button>
      </div>
      <p className="text-[11px]" style={{ color: 'var(--text-secondary)' }}>{pt('webhookSecretOnce')}</p>
      <div className="flex items-center gap-2">
        <code className="font-mono text-[11px] break-all flex-1" data-testid="pipeline-webhook-secret-value" style={{ color: 'var(--text-primary)' }}>{secret}</code>
        <CopyButton text={secret} label={pt('webhookCopyKey')} />
      </div>
      <p className="text-[11px]" style={{ color: 'var(--text-secondary)' }}>
        {trigger.auth === 'token' ? pt('webhookHowToken') : pt('webhookHowHmac')}
      </p>
      <pre className="font-mono text-[10px] whitespace-pre-wrap break-all p-2 rounded" style={{ background: 'var(--bg-hover)', color: 'var(--text-primary)' }}>
        {trigger.auth === 'token'
          ? `curl -X POST '${url}' \\\n  -H 'Content-Type: application/json' \\\n  -H 'X-Legion-Webhook-Token: <key>' \\\n  -d '{}'`
          : `body='{}'\nsig="sha256=$(printf '%s' "$body" | openssl dgst -sha256 -hmac '<key>' | sed 's/^.* //')"\ncurl -X POST '${url}' \\\n  -H 'Content-Type: application/json' \\\n  -H "X-Legion-Signature-256: $sig" \\\n  -d "$body"`}
      </pre>
    </div>
  );
}

function WebhookForm({ room, token, pipeline, trigger, onSaved, onClose }) {
  const fields = Object.keys(pipeline?.spec?.input_schema?.properties || {});
  const [auth, setAuth] = useState(trigger?.auth || 'hmac');
  const [filters, setFilters] = useState(() => (trigger?.filters || []).map(filterToRow));
  const [mapRows, setMapRows] = useState(() => mapToRows(trigger?.input_map));
  const [staticInput, setStaticInput] = useState(() => {
    const v = trigger?.input;
    return v && Object.keys(v).length ? JSON.stringify(v, null, 2) : '';
  });
  const [idem, setIdem] = useState(trigger?.idempotency_path || '');
  const [limit, setLimit] = useState(String(trigger?.max_runs_per_hour ?? 30));
  const [error, setError] = useState(null);
  const [saving, setSaving] = useState(false);

  const save = async () => {
    let input = {};
    if (staticInput.trim()) {
      try { input = JSON.parse(staticInput); } catch { setError(pt('webhookInputJson')); return; }
    }
    const body = {
      auth,
      filters: rowsToFilters(filters),
      input_map: rowsToMap(mapRows),
      input,
      idempotency_path: idem.trim() || null,
      max_runs_per_hour: Number.parseInt(limit, 10),
    };
    if (!trigger) body.type = 'webhook';
    setSaving(true); setError(null);
    const path = `/${room.id}/pipelines/${pipeline.id}/triggers${trigger ? `/${trigger.id}` : ''}`;
    const res = await pipelinesRequest(token, path, { method: trigger ? 'PATCH' : 'POST', body });
    setSaving(false);
    if (res.ok) { onSaved(res.data); return; }
    const info = responseErrors(res);
    setError([info.message, ...info.errors].join('\n'));
  };

  const label = 'block text-[11px] font-medium mb-1';
  return (
    <div className="rounded-xl p-3 flex flex-col gap-3" style={{ border: '1px solid var(--border)', background: 'var(--bg-panel)' }}
      data-testid="pipeline-webhook-form">
      <div className="flex items-center">
        <span className="text-xs font-semibold flex-1" style={{ color: 'var(--text-primary)' }}>
          {trigger ? pt('webhookEdit') : pt('webhookNew')}
        </span>
        <button type="button" aria-label={pt('close')} onClick={onClose} style={{ color: 'var(--text-muted)' }}><X size={12} /></button>
      </div>

      <div>
        <label className={label} style={{ color: 'var(--text-secondary)' }} htmlFor="pipeline-webhook-auth">{pt('webhookAuth')}</label>
        <select id="pipeline-webhook-auth" value={auth} onChange={e => setAuth(e.target.value)} className={inputCls} style={inputStyle}>
          <option value="hmac">{pt('webhookAuth_hmac')}</option>
          <option value="token">{pt('webhookAuth_token')}</option>
        </select>
      </div>

      <FilterRows rows={filters} setRows={setFilters} hint={pt('webhookPathsHint')} />

      <InputMapRows rows={mapRows} setRows={setMapRows} fields={fields} label={pt('webhookInputMap')}
        pathLabel={pt('webhookMapPath')} pathPlaceholder="pull_request.title" listId="pipeline-webhook-fields" />

      <div>
        <label className={label} style={{ color: 'var(--text-secondary)' }} htmlFor="pipeline-webhook-input">{pt('webhookStaticInput')}</label>
        <textarea id="pipeline-webhook-input" value={staticInput} onChange={e => setStaticInput(e.target.value)} rows={3}
          placeholder='{"repo": "site"}' className={`${inputCls} font-mono`} style={inputStyle} />
      </div>

      <div className="flex gap-3 flex-wrap">
        <div className="flex-1 min-w-[180px]">
          <label className={label} style={{ color: 'var(--text-secondary)' }} htmlFor="pipeline-webhook-idem">{pt('webhookIdem')}</label>
          <input id="pipeline-webhook-idem" value={idem} onChange={e => setIdem(e.target.value)} maxLength={200}
            placeholder="$headers.X-GitHub-Delivery" className={`${inputCls} font-mono`} style={inputStyle} />
          <p className="text-[10px] mt-1" style={{ color: 'var(--text-muted)' }}>{pt('webhookIdemHint')}</p>
        </div>
        <div className="w-32">
          <label className={label} style={{ color: 'var(--text-secondary)' }} htmlFor="pipeline-webhook-limit">{pt('webhookLimit')}</label>
          <input id="pipeline-webhook-limit" type="number" min={1} max={120} value={limit} onChange={e => setLimit(e.target.value)}
            className={inputCls} style={inputStyle} />
        </div>
      </div>

      {error && <pre className="text-[11px] whitespace-pre-wrap" data-testid="webhook-error" style={{ color: '#f87171' }}>{error}</pre>}
      <div className="flex justify-end gap-2">
        <button type="button" onClick={onClose} className="text-xs px-3 py-1.5 rounded-lg" style={{ color: 'var(--text-secondary)', background: 'var(--bg-hover)' }}>
          {pt('cancel')}
        </button>
        <button type="button" onClick={save} disabled={saving} className="text-xs px-3 py-1.5 rounded-lg font-medium"
          style={{ background: 'var(--accent)', color: '#fff', opacity: saving ? 0.6 : 1 }}>
          {saving ? pt('saving') : pt('save')}
        </button>
      </div>
    </div>
  );
}

function WebhookRow({ room, token, pipeline, trigger, onChanged, onEdit, onOpenRun, onSecret }) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState(null);
  const base = `/${room.id}/pipelines/${pipeline.id}/triggers/${trigger.id}`;
  const url = webhookUrl(trigger.path);
  const last = trigger.last_delivery;

  const toggle = async () => {
    setBusy(true); setError(null);
    const res = await pipelinesRequest(token, base, { method: 'PATCH', body: { enabled: !trigger.enabled } });
    setBusy(false);
    if (res.ok) onChanged(); else setError(responseErrors(res).message);
  };
  const rotate = async () => {
    if (!window.confirm(pt('webhookRotateConfirm'))) return;
    setBusy(true); setError(null);
    const res = await pipelinesRequest(token, `${base}/rotate-secret`, { method: 'POST' });
    setBusy(false);
    if (res.ok) { onSecret(res.data); onChanged(); } else setError(responseErrors(res).message);
  };
  const remove = async () => {
    if (!window.confirm(pt('webhookDeleteConfirm'))) return;
    const res = await pipelinesRequest(token, base, { method: 'DELETE' });
    if (res.ok) onChanged(); else setError(responseErrors(res).message);
  };

  return (
    <div className="rounded-lg px-3 py-2 flex flex-col gap-1.5 text-xs" style={{ border: '1px solid var(--border)', opacity: trigger.enabled ? 1 : 0.7 }}
      data-testid="pipeline-webhook-row">
      <div className="flex items-center gap-2 flex-wrap">
        <Webhook size={12} style={{ color: 'var(--text-muted)' }} />
        <span className="font-mono text-[11px] truncate flex-1 min-w-0" style={{ color: 'var(--text-primary)' }} title={url}
          data-testid="pipeline-webhook-url">{url}</span>
        <CopyButton text={url} label={pt('webhookCopyUrl')} />
        <label className="flex items-center gap-1 text-[11px] cursor-pointer" style={{ color: 'var(--text-secondary)' }}>
          <input type="checkbox" checked={trigger.enabled} disabled={busy} onChange={toggle} aria-label={pt('webhookEnabled')} />
          {trigger.enabled ? pt('scheduleOn') : pt('scheduleOff')}
        </label>
        <button type="button" onClick={rotate} disabled={busy} aria-label={pt('webhookRotate')} title={pt('webhookRotate')} style={{ color: 'var(--text-secondary)' }}><KeyRound size={12} /></button>
        <button type="button" onClick={onEdit} aria-label={pt('edit')} style={{ color: 'var(--text-secondary)' }}><Pencil size={12} /></button>
        <button type="button" onClick={remove} aria-label={pt('remove')} style={{ color: '#f87171' }}><Trash2 size={12} /></button>
      </div>
      <p className="text-[11px]" style={{ color: 'var(--text-muted)' }}>
        {trigger.auth === 'token' ? pt('webhookAuth_token') : pt('webhookAuth_hmac')}
        {' · '}{pt('webhookLimitShort', { n: trigger.max_runs_per_hour })}
        {trigger.idempotency_path && <> · {pt('webhookIdemShort')}: <span className="font-mono">{trigger.idempotency_path}</span></>}
      </p>
      {trigger.filters?.length > 0 && (
        <p className="font-mono text-[10px]" style={{ color: 'var(--text-muted)' }}>{pt('webhookFilters')}: {trigger.filters.map(filterText).join(' AND ')}</p>
      )}
      {Object.keys(trigger.input_map || {}).length > 0 && (
        <p className="font-mono text-[10px] truncate" style={{ color: 'var(--text-muted)' }}>
          {pt('webhookInputMap')}: {mapText(trigger.input_map)}
        </p>
      )}
      {last && (
        <p className="text-[11px]" style={{ color: last.result === 'queued' || last.result === 'duplicate' ? 'var(--text-muted)' : '#f59e0b' }}
          data-testid="pipeline-webhook-last">
          {pt('webhookLast', { when: new Date(last.at).toLocaleString(), result: pt(`webhookResult_${last.result}`) })}
          {last.detail ? ` (${last.detail})` : ''}
          {last.run_id && (
            <> · <button type="button" className="underline" style={{ color: 'var(--accent)' }} onClick={() => onOpenRun(last.run_id)}>{pt('scheduleOpenRun')}</button></>
          )}
        </p>
      )}
      {trigger.last_run_id && trigger.last_run_id !== last?.run_id && (
        <p className="text-[11px]" style={{ color: 'var(--text-muted)' }} data-testid="pipeline-webhook-last-run">
          {pt('webhookLastRun', { when: new Date(trigger.last_fired_at).toLocaleString() })}
          {' · '}<button type="button" className="underline" style={{ color: 'var(--accent)' }} onClick={() => onOpenRun(trigger.last_run_id)}>{pt('scheduleOpenRun')}</button>
        </p>
      )}
      {trigger.last_error && <p className="text-[11px] break-words" style={{ color: '#f87171' }}>{pt('scheduleFailed', { error: trigger.last_error })}</p>}
      {error && <p className="text-[11px]" style={{ color: '#f87171' }}>{error}</p>}
    </div>
  );
}

export function WebhookList({ room, token, pipeline, webhooks, onChanged, onOpenRun }) {
  const [editing, setEditing] = useState(null); // 'new' | trigger
  const [shown, setShown] = useState(null); // {trigger, secret}

  const saved = (data) => {
    setEditing(null);
    if (data?.secret) setShown({ trigger: data, secret: data.secret });
    onChanged();
  };

  return (
    <div className="flex flex-col gap-2" data-testid="pipeline-webhooks">
      <p className="text-[11px] font-semibold mt-2" style={{ color: 'var(--text-primary)' }}>{pt('webhooks')}</p>
      <p className="text-[11px]" style={{ color: 'var(--text-muted)' }}>{pt('webhooksHint')}</p>
      {shown && <WebhookSecret trigger={shown.trigger} secret={shown.secret} onClose={() => setShown(null)} />}
      {webhooks.length === 0 && !editing && <p className="text-xs" style={{ color: 'var(--text-muted)' }}>{pt('noWebhooks')}</p>}
      {webhooks.map(t => (editing && editing !== 'new' && editing.id === t.id ? (
        <WebhookForm key={t.id} room={room} token={token} pipeline={pipeline} trigger={t}
          onSaved={saved} onClose={() => setEditing(null)} />
      ) : (
        <WebhookRow key={t.id} room={room} token={token} pipeline={pipeline} trigger={t}
          onChanged={onChanged} onEdit={() => setEditing(t)} onOpenRun={onOpenRun}
          onSecret={(data) => setShown({ trigger: data, secret: data.secret })} />
      )))}
      {editing === 'new' ? (
        <WebhookForm room={room} token={token} pipeline={pipeline} trigger={null}
          onSaved={saved} onClose={() => setEditing(null)} />
      ) : (
        <button type="button" onClick={() => setEditing('new')} className="self-start text-xs px-2.5 py-1.5 rounded-lg flex items-center gap-1"
          style={{ color: 'var(--text-secondary)', background: 'var(--bg-hover)' }}>
          <Plus size={12} /> {pt('webhookAdd')}
        </button>
      )}
    </div>
  );
}
