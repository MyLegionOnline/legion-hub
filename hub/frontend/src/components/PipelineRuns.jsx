/* Pipeline runs: start form, history, one run's details
 * (internal design notes E6, R22).
 */
import { useCallback, useEffect, useMemo, useState } from 'react';
import { Loader2, Play, RotateCcw, Square, ChevronDown, ChevronUp, X, Clock, Webhook, Link2 } from 'lucide-react';
import { pipelinesRequest, responseErrors } from '../api/pipelines';
import { pt } from '../lib/pipelinesI18n';
import {
  inputFormFields, inputToForm, formToInput, nodeStatesFromTasks, taskNotTaken, NOT_TAKEN,
  formatDuration, formatCost, runDurationSeconds,
} from '../lib/pipelineSpec';
import { PipelineGraph } from './PipelineGraph';
import { inputCls, inputStyle, OPEN_ROOM_TAB_EVENT, RUN_STATUS_COLOR } from '../lib/pipelineUi';

const ACTIVE = new Set(['queued', 'running', 'waiting_review']);


export function RunStatusBadge({ run }) {
  const color = RUN_STATUS_COLOR[run.status] || 'var(--text-muted)';
  return (
    <span className="inline-flex items-center gap-1 text-[10px] font-medium px-1.5 py-0.5 rounded-full whitespace-nowrap"
      data-testid="run-status" data-status={run.status}
      style={{ color, border: `1px solid ${color}`, background: 'transparent' }}>
      {run.status === 'running' && <Loader2 size={9} className="animate-spin" />}
      {pt(`status_${run.status}`)}
      {run.waiting_human && run.status === 'running' ? ` · ${pt('waitingHuman')}` : ''}
    </span>
  );
}

function when(ts) {
  if (!ts) return '';
  try { return new Date(ts).toLocaleString(); } catch { return String(ts); }
}

/* ------------------------------------------------------------------------ */
/* Start form                                                                */
/* ------------------------------------------------------------------------ */

/** Fields of a run input form, from `inputFormFields(input_schema)`. */
export function InputFields({ fields, values, setValues, fieldErrors = {}, idPrefix = 'run-input' }) {
  return (
    <>
      {fields.map(f => (
        <div key={f.name}>
          <label className="block text-[11px] font-medium mb-1 font-mono" style={{ color: 'var(--text-secondary)' }} htmlFor={`${idPrefix}-${f.name}`}>
            {f.name}{f.required ? ' *' : ''}
            {f.type === 'string_list' && <span className="font-sans font-normal" style={{ color: 'var(--text-muted)' }}> ({pt('listHint')})</span>}
            {f.type === 'json' && <span className="font-sans font-normal" style={{ color: 'var(--text-muted)' }}> ({pt('jsonValue')})</span>}
          </label>
          {f.description && <p className="text-[10px] mb-1" style={{ color: 'var(--text-muted)' }}>{f.description}</p>}
          {f.type === 'boolean' ? (
            <input id={`${idPrefix}-${f.name}`} type="checkbox" checked={!!values[f.name]}
              onChange={(e) => setValues(v => ({ ...v, [f.name]: e.target.checked }))} />
          ) : f.type === 'string_list' || f.type === 'json' ? (
            <textarea id={`${idPrefix}-${f.name}`} rows={4} value={values[f.name] ?? ''}
              className={`${inputCls} ${f.type === 'json' ? 'font-mono' : ''}`} style={inputStyle}
              onChange={(e) => setValues(v => ({ ...v, [f.name]: e.target.value }))} />
          ) : (
            <input id={`${idPrefix}-${f.name}`} type={f.type === 'string' ? 'text' : 'number'} value={values[f.name] ?? ''}
              className={inputCls} style={inputStyle}
              onChange={(e) => setValues(v => ({ ...v, [f.name]: e.target.value }))} />
          )}
          {fieldErrors[f.name] && <p className="text-[11px] mt-0.5" style={{ color: '#f87171' }}>{fieldErrors[f.name]}</p>}
        </div>
      ))}
    </>
  );
}

export function RunDialog({ room, token, pipeline, initialInput, onStarted, onClose }) {
  const fields = useMemo(() => inputFormFields(pipeline?.spec?.input_schema), [pipeline]);
  const [values, setValues] = useState(() => inputToForm(fields, initialInput));
  const [fieldErrors, setFieldErrors] = useState({});
  const [error, setError] = useState(null);
  const [starting, setStarting] = useState(false);

  const start = async () => {
    const { input, errors } = formToInput(fields, values);
    setFieldErrors(errors);
    if (Object.keys(errors).length) return;
    setStarting(true); setError(null);
    const res = await pipelinesRequest(token, `/${room.id}/pipelines/${pipeline.id}/runs`, { method: 'POST', body: { input } });
    setStarting(false);
    if (res.ok) { onStarted?.(res.data); return; }
    const info = responseErrors(res);
    setError([info.message, ...info.errors].join('\n'));
  };

  return (
    <div className="fixed inset-0 z-50 flex items-center justify-center p-4" style={{ background: 'rgba(0,0,0,0.5)' }}>
      <div role="dialog" aria-label={pt('startRun')} className="w-full max-w-lg rounded-xl p-4 flex flex-col gap-3 max-h-[90vh] overflow-y-auto"
        style={{ background: 'var(--bg-panel)', border: '1px solid var(--border)' }}>
        <div className="flex items-center justify-between">
          <h3 className="text-sm font-semibold" style={{ color: 'var(--text-primary)' }}>
            {initialInput ? pt('runAgain') : pt('startRun')} · {pipeline.name}
          </h3>
          <button type="button" onClick={onClose} aria-label={pt('close')} style={{ color: 'var(--text-muted)' }}><X size={14} /></button>
        </div>
        {fields.length === 0 && <p className="text-xs" style={{ color: 'var(--text-muted)' }}>{pt('noInputFields')}</p>}
        <InputFields fields={fields} values={values} setValues={setValues} fieldErrors={fieldErrors} />
        {error && <pre className="text-[11px] whitespace-pre-wrap" data-testid="run-error" style={{ color: '#f87171' }}>{error}</pre>}
        <div className="flex justify-end gap-2">
          <button type="button" onClick={onClose} className="text-xs px-3 py-1.5 rounded-lg" style={{ color: 'var(--text-secondary)', background: 'var(--bg-hover)' }}>
            {pt('cancel')}
          </button>
          <button type="button" onClick={start} disabled={starting} className="text-xs px-3 py-1.5 rounded-lg font-medium flex items-center gap-1"
            style={{ background: 'var(--accent)', color: '#fff', opacity: starting ? 0.6 : 1 }}>
            <Play size={11} /> {starting ? pt('starting') : pt('start')}
          </button>
        </div>
      </div>
    </div>
  );
}

/* ------------------------------------------------------------------------ */
/* History                                                                   */
/* ------------------------------------------------------------------------ */

export function RunList({ room, token, pipeline, refreshTick, onOpen }) {
  const [runs, setRuns] = useState(null);
  const [error, setError] = useState(null);

  useEffect(() => {
    let alive = true;
    pipelinesRequest(token, `/${room.id}/pipelines/${pipeline.id}/runs?limit=50`).then(res => {
      if (!alive) return;
      if (res.ok) { setRuns(res.data); setError(null); } else setError(responseErrors(res).message);
    });
    return () => { alive = false; };
  }, [room.id, token, pipeline.id, refreshTick]);

  if (error) return <p className="text-xs" style={{ color: '#f87171' }}>{error}</p>;
  if (!runs) return <Loader2 size={14} className="animate-spin" style={{ color: 'var(--text-muted)' }} />;
  if (!runs.length) return <p className="text-xs" style={{ color: 'var(--text-muted)' }}>{pt('noRuns')}</p>;
  return (
    <div className="flex flex-col gap-1" data-testid="pipeline-run-list">
      {runs.map(run => (
        <button type="button" key={run.id} onClick={() => onOpen(run.id)} data-testid="pipeline-run-row"
          className="flex items-center gap-2 text-left px-3 py-2 rounded-lg text-xs hover:bg-[var(--bg-hover)]"
          style={{ border: '1px solid var(--border)' }}>
          <RunStatusBadge run={run} />
          <span style={{ color: 'var(--text-secondary)' }}>{when(run.queued_at)}</span>
          {run.trigger_type === 'cron' && <span style={{ color: 'var(--text-muted)' }} className="text-[10px] inline-flex items-center gap-0.5"><Clock size={10} /> {pt('scheduledRun')}</span>}
          {run.trigger_type === 'webhook' && <span style={{ color: 'var(--text-muted)' }} className="text-[10px] inline-flex items-center gap-0.5"><Webhook size={10} /> {pt('webhookRun')}</span>}
          {run.source && (
            <span style={{ color: 'var(--text-muted)' }} className="text-[10px] inline-flex items-center gap-0.5" data-testid="pipeline-run-source">
              <Link2 size={10} /> {pt('chainRunAfter', { name: run.source.pipeline_name || pt('chainSourceGone') })}
            </span>
          )}
          {run.version != null && <span style={{ color: 'var(--text-muted)' }}>{pt('version', { n: run.version })}</span>}
          <span className="flex-1" />
          {run.report?.cost?.usd != null && <span style={{ color: 'var(--text-muted)' }}>{formatCost(run.report.cost.usd)}</span>}
          {run.started_at && <span style={{ color: 'var(--text-muted)' }}>{formatDuration(runDurationSeconds(run))}</span>}
          <span className="font-mono text-[10px]" style={{ color: 'var(--text-muted)' }}>{run.id.slice(0, 8)}</span>
        </button>
      ))}
    </div>
  );
}

/* ------------------------------------------------------------------------ */
/* One run                                                                   */
/* ------------------------------------------------------------------------ */

function TaskRow({ task }) {
  const [open, setOpen] = useState(false);
  const hasOutput = task.output !== null && task.output !== undefined;
  const notTaken = taskNotTaken(task);
  return (
    <div className="text-[11px] flex flex-col gap-0.5 px-2 py-1.5 rounded-lg" style={{ background: 'var(--bg-card)' }} data-testid="pipeline-run-task">
      <div className="flex items-center gap-2">
        <span className="font-mono" style={{ color: 'var(--text-primary)' }}>
          {task.node_key}{task.item_index != null ? ` #${task.item_index + 1}` : ''}
        </span>
        <span className="truncate flex-1" style={{ color: 'var(--text-secondary)' }} title={task.title}>{task.title}</span>
        {notTaken ? (
          <span style={{ color: 'var(--text-muted)' }} data-testid="pipeline-task-not-taken" title={pt('notTakenReason')}>
            {pt('notTaken')}
          </span>
        ) : (
          <span style={{ color: task.state === 'completed' ? '#22c55e' : task.state === 'failed' ? '#ef4444' : 'var(--text-muted)' }}>
            {task.state}{task.stop_reason ? ` (${task.stop_reason})` : ''}
          </span>
        )}
        {hasOutput && (
          <button type="button" onClick={() => setOpen(v => !v)} className="flex items-center gap-0.5" style={{ color: 'var(--text-muted)' }}>
            {open ? <ChevronUp size={11} /> : <ChevronDown size={11} />} {open ? pt('hideOutput') : pt('fullOutput')}
          </button>
        )}
      </div>
      {open && (
        <pre className="whitespace-pre-wrap break-all font-mono max-h-72 overflow-auto p-2 rounded" data-testid="pipeline-task-output"
          style={{ background: 'var(--bg-base)', color: 'var(--text-secondary)' }}>
          {JSON.stringify(task.output, null, 2)}
        </pre>
      )}
    </div>
  );
}

/** "after Site check · run 1a2b3c4d (succeeded)": the run whose end started this one. */
function RunSource({ source, onOpenPipeline }) {
  const runId = source.run_id ? String(source.run_id) : null;
  const canOpen = Boolean(onOpenPipeline && source.pipeline_id && source.pipeline_name);
  return (
    <p className="text-[11px] flex items-center gap-1 flex-wrap" style={{ color: 'var(--text-muted)' }} data-testid="pipeline-run-detail-source">
      <Link2 size={11} /> {pt('chainRunAfter', { name: source.pipeline_name || pt('chainSourceGone') })}
      {runId && (
        <>
          {' · '}
          {canOpen ? (
            <button type="button" className="underline font-mono" style={{ color: 'var(--accent)' }}
              onClick={() => onOpenPipeline(source.pipeline_id, runId)}>{pt('chainRunRef', { id: runId.slice(0, 8) })}</button>
          ) : <span className="font-mono">{pt('chainRunRef', { id: runId.slice(0, 8) })}</span>}
        </>
      )}
      {source.status && <span>({pt(`status_${source.status}`)})</span>}
      {source.depth > 1 && <span>· {pt('chainDepth', { n: source.depth })}</span>}
    </p>
  );
}

export function RunDetail({ room, token, pipeline, runId, refreshTick, onBack, onRunAgain, onOpenPipeline }) {
  const [run, setRun] = useState(null);
  const [spec, setSpec] = useState(null);
  const [error, setError] = useState(null);
  const [cancelling, setCancelling] = useState(false);

  const load = useCallback(async () => {
    const res = await pipelinesRequest(token, `/${room.id}/pipeline-runs/${runId}`);
    if (!res.ok) { setError(responseErrors(res).message); return; }
    setRun(res.data);
    setError(null);
  }, [room.id, runId, token]);

  useEffect(() => { load(); }, [load, refreshTick]);

  // The graph of the version this run pinned.
  const version = run?.version;
  useEffect(() => {
    if (version == null) return undefined;
    let alive = true;
    pipelinesRequest(token, `/${room.id}/pipelines/${pipeline.id}/versions/${version}`).then(res => {
      if (alive && res.ok) setSpec(res.data.spec);
    });
    return () => { alive = false; };
  }, [room.id, token, pipeline.id, version]);

  const cancel = async () => {
    if (!window.confirm(pt('cancelRunConfirm'))) return;
    setCancelling(true);
    const res = await pipelinesRequest(token, `/${room.id}/pipeline-runs/${runId}/cancel`, { method: 'POST' });
    setCancelling(false);
    if (res.ok) load(); else setError(responseErrors(res).message);
  };

  if (error && !run) return <p className="text-xs p-4" style={{ color: '#f87171' }}>{error}</p>;
  if (!run) return <div className="p-4"><Loader2 size={14} className="animate-spin" style={{ color: 'var(--text-muted)' }} /></div>;

  const tasks = (run.tasks || []).filter(t => t.state !== 'continued');
  const statuses = spec ? nodeStatesFromTasks(spec, tasks, run.nodes) : null;
  const report = run.report || null;
  // Steps with no task: the final report lists them; while running, the run's
  // own node states show the steps already not taken.
  const taskless = report?.nodes
    ? report.nodes.filter(r => !r.task_id)
    : Object.entries(run.nodes || {})
      .filter(([k, v]) => v?.status === NOT_TAKEN && !tasks.some(t => t.node_key === k))
      .map(([k, v]) => ({ key: k, status: v.status, reason: v.reason }));
  const facts = [
    run.started_at ? `${pt('duration')}: ${formatDuration(runDurationSeconds(run))}` : null,
    report?.cost?.usd != null ? `${pt('cost')}: ${formatCost(report.cost.usd)}` : null,
    run.trigger_type && !run.source ? `${pt('trigger')}: ${run.trigger_type}` : null,
    run.run_branch ? `${pt('branch')}: ${run.run_branch}` : null,
  ].filter(Boolean);
  const openTab = (tab) => window.dispatchEvent(new CustomEvent(OPEN_ROOM_TAB_EVENT, { detail: { tab } }));

  return (
    <div className="flex flex-col gap-3" data-testid="pipeline-run-detail">
      <div className="flex items-center gap-2 flex-wrap">
        <button type="button" onClick={onBack} className="text-xs px-2 py-1 rounded-lg" style={{ color: 'var(--text-secondary)', background: 'var(--bg-hover)' }}>
          {pt('back')}
        </button>
        <RunStatusBadge run={run} />
        <span className="text-xs" style={{ color: 'var(--text-secondary)' }}>{when(run.queued_at)}</span>
        <span className="font-mono text-[10px]" style={{ color: 'var(--text-muted)' }}>{run.id}</span>
        <span className="flex-1" />
        {ACTIVE.has(run.status) && (
          <button type="button" onClick={cancel} disabled={cancelling} className="text-xs px-2.5 py-1 rounded-lg flex items-center gap-1"
            style={{ color: '#f87171', border: '1px solid rgba(248,113,113,0.4)', opacity: cancelling ? 0.6 : 1 }}>
            <Square size={11} /> {pt('cancelRun')}
          </button>
        )}
        <button type="button" onClick={() => onRunAgain(run.input)} className="text-xs px-2.5 py-1 rounded-lg flex items-center gap-1"
          style={{ color: 'var(--accent)', border: '1px solid var(--accent)' }}>
          <RotateCcw size={11} /> {pt('runAgain')}
        </button>
      </div>
      {facts.length > 0 && <p className="text-[11px]" style={{ color: 'var(--text-muted)' }}>{facts.join(' · ')}</p>}
      {run.source && <RunSource source={run.source} onOpenPipeline={onOpenPipeline} />}
      {run.status === 'waiting_review' && <p className="text-xs" style={{ color: '#a78bfa' }}>{pt('reviewPending')}</p>}
      {run.error && <p className="text-xs" style={{ color: '#f87171' }}>{pt('runError')}: {run.error}</p>}
      {error && <p className="text-xs" style={{ color: '#f87171' }}>{error}</p>}

      <div className="flex flex-col lg:flex-row gap-3">
        <div className="flex-1 min-w-0 flex flex-col gap-2">
          <div className="flex items-center gap-2">
            <h4 className="text-xs font-semibold" style={{ color: 'var(--text-primary)' }}>{pt('tasks')}</h4>
            <span className="flex-1" />
            <button type="button" className="text-[11px] underline" style={{ color: 'var(--text-muted)' }} onClick={() => openTab('board')}>{pt('openBoard')}</button>
            <button type="button" className="text-[11px] underline" style={{ color: 'var(--text-muted)' }} onClick={() => openTab('sessions')}>{pt('openSessions')}</button>
          </div>
          {tasks.length === 0 && <p className="text-xs" style={{ color: 'var(--text-muted)' }}>{pt('noTasks')}</p>}
          {tasks.map(t => <TaskRow key={t.id} task={t} />)}
          {taskless.length > 0 && (
            <div className="flex flex-col gap-0.5">
              {taskless.map((r, i) => (
                <p key={i} className="text-[11px]" style={{ color: 'var(--text-muted)' }} data-testid="pipeline-run-taskless" data-status={r.status}>
                  <span className="font-mono">{r.key}</span> — {r.status === NOT_TAKEN ? pt('notTaken') : r.status}
                  {r.reason ? ` (${r.reason})` : r.status === NOT_TAKEN ? ` (${pt('notTakenReason')})` : ''}
                </p>
              ))}
            </div>
          )}
          <details className="text-[11px]">
            <summary style={{ color: 'var(--text-muted)', cursor: 'pointer' }}>{pt('inputValue')}</summary>
            <pre className="whitespace-pre-wrap break-all font-mono p-2 rounded mt-1" style={{ background: 'var(--bg-card)', color: 'var(--text-secondary)' }}>
              {JSON.stringify(run.input ?? {}, null, 2)}
            </pre>
          </details>
        </div>
        {spec && (
          <div className="flex-shrink-0 overflow-auto rounded-xl p-2" style={{ border: '1px solid var(--border)', maxWidth: '100%' }}>
            <PipelineGraph spec={spec} statuses={statuses} />
          </div>
        )}
      </div>
    </div>
  );
}
