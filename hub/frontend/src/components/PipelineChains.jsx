/* Chain triggers: run this pipeline after another one of the room ends
 * (internal design notes E4, R1–R7).
 *
 * The trigger lives on the pipeline it starts. The form picks the source, the
 * statuses of its end that count, a filter and an input map over the event
 * (`run.*` — the source run's report and `run.nodes_by_key.<step>.status`,
 * `outputs.<step>` — full step outputs) and the hourly limit. A loop in the
 * room's chain graph comes back from the API as a 422 and is shown as is.
 */
import { useEffect, useState } from 'react';
import { Link2, Pencil, Plus, Trash2, X } from 'lucide-react';
import { pipelinesRequest, responseErrors } from '../api/pipelines';
import { pt } from '../lib/pipelinesI18n';
import { inputCls, inputStyle } from '../lib/pipelineUi';
import { FilterRows, InputMapRows } from './PipelineTriggerFields';
import { filterToRow, rowsToFilters, mapToRows, rowsToMap, filterText, mapText, CHAIN_TYPE, CHAIN_STATUSES } from '../lib/triggerFields';

const DEFAULT_LIMIT = 20;
const MAX_LIMIT = 120;

function statusList(statuses) {
  return (statuses || ['succeeded']).map(s => pt(`status_${s}`)).join(', ');
}

/** The room's other live pipelines, for the source picker. */
function useSources(room, token, selfId) {
  const [sources, setSources] = useState(null);
  useEffect(() => {
    let alive = true;
    pipelinesRequest(token, `/${room.id}/pipelines`).then(res => {
      if (alive) setSources(res.ok ? res.data.filter(p => p.id !== selfId && !p.archived_at) : []);
    });
    return () => { alive = false; };
  }, [room.id, token, selfId]);
  return sources;
}

function ChainForm({ room, token, pipeline, trigger, onSaved, onClose }) {
  const fields = Object.keys(pipeline?.spec?.input_schema?.properties || {});
  const sources = useSources(room, token, pipeline.id);
  const [source, setSource] = useState(trigger?.source_pipeline_id || '');
  const [statuses, setStatuses] = useState(() => trigger?.statuses || ['succeeded']);
  const [filters, setFilters] = useState(() => (trigger?.filters || []).map(filterToRow));
  const [mapRows, setMapRows] = useState(() => mapToRows(trigger?.input_map));
  const [staticInput, setStaticInput] = useState(() => {
    const v = trigger?.input;
    return v && Object.keys(v).length ? JSON.stringify(v, null, 2) : '';
  });
  const [limit, setLimit] = useState(String(trigger?.max_runs_per_hour ?? DEFAULT_LIMIT));
  const [error, setError] = useState(null);
  const [saving, setSaving] = useState(false);

  // An archived source of a saved trigger is not in the list: keep it pickable.
  const options = [...(sources || [])];
  if (trigger?.source_pipeline && !options.some(p => p.id === trigger.source_pipeline_id)) {
    options.push({ id: trigger.source_pipeline_id, name: trigger.source_pipeline.name, archived: trigger.source_pipeline.archived });
  }

  const toggleStatus = (s) => setStatuses(cur => (cur.includes(s) ? cur.filter(x => x !== s) : [...cur, s]));

  const save = async () => {
    let input = {};
    if (staticInput.trim()) {
      try { input = JSON.parse(staticInput); } catch { setError(pt('webhookInputJson')); return; }
    }
    const body = {
      source_pipeline_id: source,
      statuses: CHAIN_STATUSES.filter(s => statuses.includes(s)),
      filters: rowsToFilters(filters),
      input_map: rowsToMap(mapRows),
      input,
      max_runs_per_hour: Number.parseInt(limit, 10),
    };
    if (!trigger) body.type = CHAIN_TYPE;
    setSaving(true); setError(null);
    const path = `/${room.id}/pipelines/${pipeline.id}/triggers${trigger ? `/${trigger.id}` : ''}`;
    const res = await pipelinesRequest(token, path, { method: trigger ? 'PATCH' : 'POST', body });
    setSaving(false);
    if (res.ok) { onSaved(res.data); return; }
    const info = responseErrors(res);
    setError([info.message, ...info.errors].join('\n'));
  };

  const label = 'block text-[11px] font-medium mb-1';
  const blocked = saving || !source || statuses.length === 0;
  return (
    <div className="rounded-xl p-3 flex flex-col gap-3" style={{ border: '1px solid var(--border)', background: 'var(--bg-panel)' }}
      data-testid="pipeline-chain-form">
      <div className="flex items-center">
        <span className="text-xs font-semibold flex-1" style={{ color: 'var(--text-primary)' }}>
          {trigger ? pt('chainEdit') : pt('chainNew')}
        </span>
        <button type="button" aria-label={pt('close')} onClick={onClose} style={{ color: 'var(--text-muted)' }}><X size={12} /></button>
      </div>

      <div>
        <label className={label} style={{ color: 'var(--text-secondary)' }} htmlFor="pipeline-chain-source">{pt('chainSource')}</label>
        <select id="pipeline-chain-source" value={source} onChange={e => setSource(e.target.value)} className={inputCls} style={inputStyle}>
          <option value="">{sources ? pt('chainSourcePick') : pt('loading')}</option>
          {options.map(p => (
            <option key={p.id} value={p.id}>{p.name}{p.archived ? ` (${pt('chainArchived')})` : ''}</option>
          ))}
        </select>
        {sources && sources.length === 0 && !trigger && (
          <p className="text-[10px] mt-1" style={{ color: 'var(--text-muted)' }}>{pt('chainNoSources')}</p>
        )}
      </div>

      <div>
        <p className={label} style={{ color: 'var(--text-secondary)' }}>{pt('chainStatuses')}</p>
        <div className="flex gap-3 flex-wrap">
          {CHAIN_STATUSES.map(s => (
            <label key={s} className="flex items-center gap-1 text-[11px] cursor-pointer" style={{ color: 'var(--text-primary)' }}>
              <input type="checkbox" checked={statuses.includes(s)} onChange={() => toggleStatus(s)} aria-label={pt(`status_${s}`)} />
              {pt(`status_${s}`)}
            </label>
          ))}
        </div>
        {statuses.length === 0 && <p className="text-[10px] mt-1" style={{ color: '#f87171' }}>{pt('chainStatusesNone')}</p>}
      </div>

      <FilterRows rows={filters} setRows={setFilters} hint={pt('chainPathsHint')} pathPlaceholder="outputs.check.ok"
        testId="pipeline-chain-filter" />

      <InputMapRows rows={mapRows} setRows={setMapRows} fields={fields} label={pt('chainInputMap')}
        pathLabel={pt('chainMapPath')} pathPlaceholder="outputs.check.problems" listId="pipeline-chain-fields"
        testId="pipeline-chain-map" />

      <div>
        <label className={label} style={{ color: 'var(--text-secondary)' }} htmlFor="pipeline-chain-input">{pt('chainStaticInput')}</label>
        <textarea id="pipeline-chain-input" value={staticInput} onChange={e => setStaticInput(e.target.value)} rows={3}
          placeholder='{"channel": "ops"}' className={`${inputCls} font-mono`} style={inputStyle} />
      </div>

      <div className="w-32">
        <label className={label} style={{ color: 'var(--text-secondary)' }} htmlFor="pipeline-chain-limit">{pt('webhookLimit')}</label>
        <input id="pipeline-chain-limit" type="number" min={1} max={MAX_LIMIT} value={limit} onChange={e => setLimit(e.target.value)}
          className={inputCls} style={inputStyle} />
      </div>

      <p className="text-[10px]" style={{ color: 'var(--text-muted)' }}>{pt('triggerProposalPaid')}</p>
      {error && <pre className="text-[11px] whitespace-pre-wrap" data-testid="chain-error" style={{ color: '#f87171' }}>{error}</pre>}
      <div className="flex justify-end gap-2">
        <button type="button" onClick={onClose} className="text-xs px-3 py-1.5 rounded-lg" style={{ color: 'var(--text-secondary)', background: 'var(--bg-hover)' }}>
          {pt('cancel')}
        </button>
        <button type="button" onClick={save} disabled={blocked} className="text-xs px-3 py-1.5 rounded-lg font-medium"
          style={{ background: 'var(--accent)', color: '#fff', opacity: blocked ? 0.6 : 1 }}>
          {saving ? pt('saving') : pt('save')}
        </button>
      </div>
    </div>
  );
}

function SourceLink({ trigger, onOpenPipeline }) {
  const src = trigger.source_pipeline;
  if (!src) return <span style={{ color: '#f87171' }}>{pt('chainSourceGone')}</span>;
  return (
    <button type="button" className="underline font-medium" style={{ color: 'var(--text-primary)' }}
      data-testid="pipeline-chain-source" onClick={() => onOpenPipeline?.(src.id)}>
      {src.name}{src.archived ? ` (${pt('chainArchived')})` : ''}
    </button>
  );
}

function ChainRow({ room, token, pipeline, trigger, onChanged, onEdit, onOpenRun, onOpenPipeline }) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState(null);
  const base = `/${room.id}/pipelines/${pipeline.id}/triggers/${trigger.id}`;
  const last = trigger.last_event;

  const toggle = async () => {
    setBusy(true); setError(null);
    const res = await pipelinesRequest(token, base, { method: 'PATCH', body: { enabled: !trigger.enabled } });
    setBusy(false);
    if (res.ok) onChanged(); else setError(responseErrors(res).message);
  };
  const remove = async () => {
    if (!window.confirm(pt('chainDeleteConfirm'))) return;
    const res = await pipelinesRequest(token, base, { method: 'DELETE' });
    if (res.ok) onChanged(); else setError(responseErrors(res).message);
  };
  const quiet = !last || ['queued', 'duplicate', 'filtered', 'status_not_listened'].includes(last.result);

  return (
    <div className="rounded-lg px-3 py-2 flex flex-col gap-1.5 text-xs" style={{ border: '1px solid var(--border)', opacity: trigger.enabled ? 1 : 0.7 }}
      data-testid="pipeline-chain-row">
      <div className="flex items-center gap-2 flex-wrap">
        <Link2 size={12} style={{ color: 'var(--text-muted)' }} />
        <span className="flex-1 min-w-0" style={{ color: 'var(--text-secondary)' }} data-testid="pipeline-chain-summary">
          {pt('chainAfter')} <SourceLink trigger={trigger} onOpenPipeline={onOpenPipeline} /> {pt('chainEnds', { statuses: statusList(trigger.statuses) })}
        </span>
        <label className="flex items-center gap-1 text-[11px] cursor-pointer" style={{ color: 'var(--text-secondary)' }}>
          <input type="checkbox" checked={trigger.enabled} disabled={busy} onChange={toggle} aria-label={pt('chainEnabled')} />
          {trigger.enabled ? pt('scheduleOn') : pt('scheduleOff')}
        </label>
        <button type="button" onClick={onEdit} aria-label={pt('edit')} style={{ color: 'var(--text-secondary)' }}><Pencil size={12} /></button>
        <button type="button" onClick={remove} aria-label={pt('remove')} style={{ color: '#f87171' }}><Trash2 size={12} /></button>
      </div>
      <p className="text-[11px]" style={{ color: 'var(--text-muted)' }}>{pt('webhookLimitShort', { n: trigger.max_runs_per_hour })}</p>
      {trigger.filters?.length > 0 && (
        <p className="font-mono text-[10px]" style={{ color: 'var(--text-muted)' }}>{pt('webhookFilters')}: {trigger.filters.map(filterText).join(' AND ')}</p>
      )}
      {Object.keys(trigger.input_map || {}).length > 0 && (
        <p className="font-mono text-[10px] truncate" style={{ color: 'var(--text-muted)' }}>{pt('chainInputMap')}: {mapText(trigger.input_map)}</p>
      )}
      {trigger.input && Object.keys(trigger.input).length > 0 && (
        <p className="font-mono text-[10px] truncate" style={{ color: 'var(--text-muted)' }}>{pt('scheduleInput')}: {JSON.stringify(trigger.input)}</p>
      )}
      {last && (
        <p className="text-[11px]" style={{ color: quiet ? 'var(--text-muted)' : '#f59e0b' }} data-testid="pipeline-chain-last">
          {pt('chainLast', {
            when: new Date(last.at).toLocaleString(),
            status: last.source_status ? pt(`status_${last.source_status}`) : '?',
            result: pt(`chainResult_${last.result}`),
          })}
          {last.detail && last.result !== 'status_not_listened' ? ` (${last.detail})` : ''}
          {last.source_run_id && trigger.source_pipeline && (
            <> · <button type="button" className="underline" style={{ color: 'var(--accent)' }}
              onClick={() => onOpenPipeline?.(trigger.source_pipeline.id, last.source_run_id)}>{pt('chainOpenSourceRun')}</button></>
          )}
          {last.run_id && (
            <> · <button type="button" className="underline" style={{ color: 'var(--accent)' }} onClick={() => onOpenRun(last.run_id)}>{pt('scheduleOpenRun')}</button></>
          )}
        </p>
      )}
      {trigger.last_error && <p className="text-[11px] break-words" style={{ color: '#f87171' }}>{pt('scheduleFailed', { error: trigger.last_error })}</p>}
      {error && <p className="text-[11px]" style={{ color: '#f87171' }}>{error}</p>}
    </div>
  );
}

export function ChainList({ room, token, pipeline, chains, onChanged, onOpenRun, onOpenPipeline }) {
  const [editing, setEditing] = useState(null); // 'new' | trigger
  const saved = () => { setEditing(null); onChanged(); };
  return (
    <div className="flex flex-col gap-2" data-testid="pipeline-chains">
      <p className="text-[11px] font-semibold mt-2" style={{ color: 'var(--text-primary)' }}>{pt('chains')}</p>
      <p className="text-[11px]" style={{ color: 'var(--text-muted)' }}>{pt('chainsHint')}</p>
      {chains.length === 0 && !editing && <p className="text-xs" style={{ color: 'var(--text-muted)' }}>{pt('noChains')}</p>}
      {chains.map(t => (editing && editing !== 'new' && editing.id === t.id ? (
        <ChainForm key={t.id} room={room} token={token} pipeline={pipeline} trigger={t} onSaved={saved} onClose={() => setEditing(null)} />
      ) : (
        <ChainRow key={t.id} room={room} token={token} pipeline={pipeline} trigger={t}
          onChanged={onChanged} onEdit={() => setEditing(t)} onOpenRun={onOpenRun} onOpenPipeline={onOpenPipeline} />
      )))}
      {editing === 'new' ? (
        <ChainForm room={room} token={token} pipeline={pipeline} trigger={null} onSaved={saved} onClose={() => setEditing(null)} />
      ) : (
        <button type="button" onClick={() => setEditing('new')} className="self-start text-xs px-2.5 py-1.5 rounded-lg flex items-center gap-1"
          style={{ color: 'var(--text-secondary)', background: 'var(--bg-hover)' }}>
          <Plus size={12} /> {pt('chainAdd')}
        </button>
      )}
    </div>
  );
}

/** "Runs next: B, C" under a pipeline's title: the other side of the link. */
export function RunsNext({ pipeline, onOpenPipeline }) {
  const next = pipeline?.downstream || [];
  if (!next.length) return null;
  return (
    <p className="text-[11px] flex items-center gap-1 flex-wrap" style={{ color: 'var(--text-muted)' }} data-testid="pipeline-runs-next">
      <Link2 size={11} /> {pt('chainRunsNext')}
      {next.map((d, i) => (
        <span key={d.trigger_id}>
          {i > 0 && ', '}
          <button type="button" className="underline" style={{ color: d.enabled ? 'var(--text-secondary)' : 'var(--text-muted)' }}
            title={pt('chainEnds', { statuses: statusList(d.statuses) })}
            onClick={() => onOpenPipeline?.(d.pipeline_id)}>
            {d.pipeline_name || d.pipeline_id}
          </button>
          {!d.enabled && ` (${pt('scheduleOff')})`}
        </span>
      ))}
    </p>
  );
}
