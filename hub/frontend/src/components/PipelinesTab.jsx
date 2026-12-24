/* Room tab "Pipelines" (internal design notes E6, R1, R14).
 *
 * list      — the room's pipelines with their last run; New, Import.
 * editor    — PipelineEditor (new or a new version of one).
 * pipeline  — one pipeline: runs, triggers (E8 schedules, E9 webhooks, chain triggers), versions (view, roll back), graph, export;
 *             "Runs next" names the pipelines its end starts.
 * run       — one run: tasks with outputs, graph with statuses, cancel, Run again.
 *
 * Live: ChatWindow re-emits the room's `pipeline_run` WS frames as the window
 * event `legion:pipeline-run`; any frame for this room refreshes what is shown.
 */
import { useCallback, useEffect, useState } from 'react';
import { Workflow, Plus, Upload, Download, Play, Pencil, Archive, RefreshCw, Loader2, X } from 'lucide-react';
import { pipelinesRequest, responseErrors } from '../api/pipelines';
import { pt } from '../lib/pipelinesI18n';
import { onRoomAgentsChanged } from '../lib/roomAgents';
import { formatCost } from '../lib/pipelineSpec';
import { PipelineEditor } from './PipelineEditor';
import { inputCls, inputStyle, PIPELINE_RUN_EVENT } from '../lib/pipelineUi';
import { PipelineGraph } from './PipelineGraph';
import { RunDialog, RunList, RunDetail, RunStatusBadge } from './PipelineRuns';
import { TriggerList } from './PipelineTriggers';
import { RunsNext } from './PipelineChains';


function useRoomAgents(roomId, token) {
  const [agents, setAgents] = useState([]);
  const load = useCallback(() => {
    fetch(`${import.meta.env.VITE_API_URL || ''}/api/v1/rooms/${roomId}/members`, { headers: { Authorization: `Bearer ${token}` } })
      .then(r => (r.ok ? r.json() : null))
      .then(d => { if (d) setAgents(d.agents || []); })
      .catch(() => {});
  }, [roomId, token]);
  useEffect(() => { load(); }, [load]);
  useEffect(() => onRoomAgentsChanged(roomId, load), [roomId, load]);
  return agents;
}

function download(filename, data) {
  const blob = new Blob([JSON.stringify(data, null, 2)], { type: 'application/json' });
  const url = URL.createObjectURL(blob);
  const a = document.createElement('a');
  a.href = url;
  a.download = filename;
  document.body.appendChild(a);
  a.click();
  a.remove();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}

function slug(name) {
  return (name || 'pipeline').toLowerCase().replace(/[^a-z0-9]+/g, '-').replace(/^-|-$/g, '') || 'pipeline';
}

const btn = 'text-xs px-2.5 py-1.5 rounded-lg flex items-center gap-1';
const btnStyle = { color: 'var(--text-secondary)', background: 'var(--bg-hover)' };

export function PipelinesTab({ room, token, focus = null }) {
  const agents = useRoomAgents(room.id, token);
  const [view, setView] = useState({ name: 'list' });
  const [pipelines, setPipelines] = useState(null);
  const [loadError, setLoadError] = useState(null);
  const [tick, setTick] = useState(0);
  const [runDialog, setRunDialog] = useState(null); // {pipeline, input}
  const [importOpen, setImportOpen] = useState(false);
  const [notice, setNotice] = useState(null);

  const loadList = useCallback(async () => {
    const res = await pipelinesRequest(token, `/${room.id}/pipelines`);
    if (res.ok) { setPipelines(res.data); setLoadError(null); } else setLoadError(responseErrors(res).message);
  }, [room.id, token]);

  useEffect(() => { loadList(); }, [loadList, tick]);

  useEffect(() => {
    const onFrame = (e) => {
      const roomId = e.detail?.room_id;
      if (!roomId || roomId === String(room.id)) setTick(t => t + 1);
    };
    window.addEventListener(PIPELINE_RUN_EVENT, onFrame);
    return () => window.removeEventListener(PIPELINE_RUN_EVENT, onFrame);
  }, [room.id]);

  const openPipeline = useCallback(async (id, runId = null) => {
    const res = await pipelinesRequest(token, `/${room.id}/pipelines/${id}`);
    if (res.ok) setView({ name: 'pipeline', pipeline: res.data, section: 'runs', runId });
    else setLoadError(responseErrors(res).message);
  }, [room.id, token]);

  // A chat card asked to show a pipeline or one of its runs.
  useEffect(() => {
    if (focus?.pipelineId) openPipeline(focus.pipelineId, focus.runId);
  }, [focus, openPipeline]);

  const startRun = async (p, input = null) => {
    // The list has no spec; the run form needs the input schema.
    let full = p;
    if (!p.spec) {
      const res = await pipelinesRequest(token, `/${room.id}/pipelines/${p.id}`);
      if (!res.ok) { setLoadError(responseErrors(res).message); return; }
      full = res.data;
    }
    setRunDialog({ pipeline: full, input });
  };

  let body;
  if (view.name === 'editor') {
    body = (
      <PipelineEditor room={room} token={token} agents={agents} pipeline={view.pipeline}
        onClose={() => (view.pipeline ? setView({ name: 'pipeline', pipeline: view.pipeline, section: 'runs' }) : setView({ name: 'list' }))}
        onSaved={(saved) => {
          setNotice(pt('saved', { n: saved.current_version }));
          setTick(t => t + 1);
          setView({ name: 'pipeline', pipeline: saved, section: 'runs' });
        }} />
    );
  } else if (view.name === 'pipeline') {
    body = (
      <PipelineView room={room} token={token} pipeline={view.pipeline} section={view.section} tick={tick} agents={agents}
        setSection={(section) => setView(v => ({ ...v, section, runId: null }))}
        runId={view.runId}
        openRun={(runId) => setView(v => ({ ...v, runId }))}
        openPipeline={openPipeline}
        onBack={() => setView({ name: 'list' })}
        onEdit={() => setView({ name: 'editor', pipeline: view.pipeline })}
        onRun={(input) => startRun(view.pipeline, input)}
        onChanged={(p, msg) => { if (msg) setNotice(msg); setTick(t => t + 1); setView(v => ({ ...v, pipeline: p })); }}
        onArchived={() => { setTick(t => t + 1); setView({ name: 'list' }); }} />
    );
  } else {
    body = (
      <div className="flex-1 overflow-y-auto p-4 flex flex-col gap-3">
        <div className="flex items-center gap-2">
          <Workflow size={15} style={{ color: '#a78bfa' }} />
          <h2 className="text-sm font-semibold flex-1" style={{ color: 'var(--text-primary)' }}>{pt('title')}</h2>
          <button type="button" className={btn} style={btnStyle} onClick={() => setTick(t => t + 1)} aria-label={pt('refresh')} title={pt('refresh')}>
            <RefreshCw size={12} />
          </button>
          <button type="button" className={btn} style={btnStyle} onClick={() => setImportOpen(true)}>
            <Upload size={12} /> {pt('import')}
          </button>
          <button type="button" className={btn} style={{ background: 'var(--accent)', color: '#fff' }} onClick={() => setView({ name: 'editor', pipeline: null })}>
            <Plus size={12} /> {pt('newPipeline')}
          </button>
        </div>
        {loadError && (
          <div className="text-xs flex items-center gap-2" style={{ color: '#f87171' }}>
            {pt('loadFailed', { error: loadError })}
            <button type="button" className="underline" onClick={() => setTick(t => t + 1)}>{pt('retry')}</button>
          </div>
        )}
        {!pipelines && !loadError && <Loader2 size={14} className="animate-spin" style={{ color: 'var(--text-muted)' }} />}
        {pipelines && pipelines.length === 0 && (
          <p className="text-xs" style={{ color: 'var(--text-muted)' }}>{pt('empty')}</p>
        )}
        <div className="flex flex-col gap-2" data-testid="pipeline-list">
          {(pipelines || []).map(p => (
            <div key={p.id} className="rounded-xl p-3 flex items-center gap-3" data-testid="pipeline-row"
              style={{ background: 'var(--bg-panel)', border: '1px solid var(--border)' }}>
              <button type="button" className="flex-1 min-w-0 text-left" onClick={() => openPipeline(p.id)}>
                <p className="text-sm font-medium truncate" style={{ color: 'var(--text-primary)' }}>
                  {p.name} <span className="text-[11px] font-normal" style={{ color: 'var(--text-muted)' }}>{pt('version', { n: p.current_version })}</span>
                </p>
                {p.description && <p className="text-[11px] truncate" style={{ color: 'var(--text-secondary)' }}>{p.description}</p>}
                <div className="flex items-center gap-2 mt-1 text-[11px]" style={{ color: 'var(--text-muted)' }}>
                  {p.last_run ? (
                    <>
                      <span>{pt('lastRun')}:</span>
                      <RunStatusBadge run={p.last_run} />
                      <span>{new Date(p.last_run.queued_at).toLocaleString()}</span>
                      {p.last_run.report?.cost?.usd != null && <span>{formatCost(p.last_run.report.cost.usd)}</span>}
                    </>
                  ) : <span>{pt('neverRun')}</span>}
                </div>
              </button>
              <button type="button" className={btn} style={{ color: 'var(--accent)', border: '1px solid var(--accent)' }} onClick={() => startRun(p)}>
                <Play size={12} /> {pt('run')}
              </button>
            </div>
          ))}
        </div>
      </div>
    );
  }

  return (
    <div className="flex flex-col h-full min-h-0 relative" style={{ background: 'var(--bg-base)' }} data-testid="pipelines-tab">
      {notice && (
        <div className="flex-shrink-0 flex items-center gap-2 px-4 py-1.5 text-xs" style={{ background: 'rgba(34,197,94,0.08)', color: '#22c55e' }} role="status">
          <span className="flex-1">{notice}</span>
          <button type="button" aria-label={pt('close')} onClick={() => setNotice(null)}><X size={12} /></button>
        </div>
      )}
      {body}
      {runDialog && (
        <RunDialog room={room} token={token} pipeline={runDialog.pipeline} initialInput={runDialog.input}
          onClose={() => setRunDialog(null)}
          onStarted={(run) => {
            const p = runDialog.pipeline;
            setRunDialog(null);
            setTick(t => t + 1);
            setView({ name: 'pipeline', pipeline: p, section: 'runs', runId: run.id });
          }} />
      )}
      {importOpen && (
        <ImportDialog room={room} token={token} agents={agents} onClose={() => setImportOpen(false)}
          onImported={(p) => {
            setImportOpen(false);
            setNotice(pt('importDone'));
            setTick(t => t + 1);
            setView({ name: 'pipeline', pipeline: p, section: 'runs' });
          }} />
      )}
    </div>
  );
}

/* ------------------------------------------------------------------------ */
/* One pipeline                                                              */
/* ------------------------------------------------------------------------ */

function PipelineView({ room, token, pipeline, section, setSection, runId, openRun, openPipeline, tick, onBack, onEdit, onRun, onChanged, onArchived }) {
  const doExport = async () => {
    const res = await pipelinesRequest(token, `/${room.id}/pipelines/${pipeline.id}/export`);
    if (res.ok) download(`${slug(pipeline.name)}.pipeline.json`, res.data);
  };
  const doArchive = async () => {
    if (!window.confirm(pt('archiveConfirm', { name: pipeline.name }))) return;
    const res = await pipelinesRequest(token, `/${room.id}/pipelines/${pipeline.id}`, { method: 'DELETE' });
    if (res.ok) onArchived();
  };
  const tabs = [{ id: 'runs', label: pt('runs') }, { id: 'triggers', label: pt('triggers') }, { id: 'versions', label: pt('versions') }];

  return (
    <div className="flex-1 overflow-y-auto p-4 flex flex-col gap-3" data-testid="pipeline-view">
      <div className="flex items-center gap-2 flex-wrap">
        <button type="button" onClick={onBack} className={btn} style={btnStyle}>{pt('back')}</button>
        <h2 className="text-sm font-semibold flex-1 truncate" style={{ color: 'var(--text-primary)' }}>
          {pipeline.name} <span className="text-[11px] font-normal" style={{ color: 'var(--text-muted)' }}>{pt('version', { n: pipeline.current_version })}</span>
        </h2>
        <button type="button" className={btn} style={{ background: 'var(--accent)', color: '#fff' }} onClick={() => onRun(null)}>
          <Play size={12} /> {pt('run')}
        </button>
        <button type="button" className={btn} style={btnStyle} onClick={onEdit}><Pencil size={12} /> {pt('edit')}</button>
        <button type="button" className={btn} style={btnStyle} onClick={doExport}><Download size={12} /> {pt('export')}</button>
        <button type="button" className={btn} style={{ ...btnStyle, color: '#f87171' }} onClick={doArchive}><Archive size={12} /> {pt('archive')}</button>
      </div>
      {pipeline.description && <p className="text-xs" style={{ color: 'var(--text-secondary)' }}>{pipeline.description}</p>}
      <RunsNext pipeline={pipeline} onOpenPipeline={openPipeline} />

      {runId ? (
        <RunDetail room={room} token={token} pipeline={pipeline} runId={runId} refreshTick={tick}
          onOpenPipeline={openPipeline}
          onBack={() => openRun(null)} onRunAgain={(input) => onRun(input ?? {})} />
      ) : (
        <div className="flex flex-col lg:flex-row gap-4">
          <div className="flex-1 min-w-0 flex flex-col gap-2">
            <div className="flex gap-1 border-b" style={{ borderColor: 'var(--border)' }}>
              {tabs.map(t => (
                <button type="button" key={t.id} onClick={() => setSection(t.id)} className="px-3 py-1.5 text-xs"
                  style={{ color: section === t.id ? 'var(--accent)' : 'var(--text-secondary)', borderBottom: section === t.id ? '2px solid var(--accent)' : '2px solid transparent', marginBottom: -1 }}>
                  {t.label}
                </button>
              ))}
            </div>
            {section === 'versions'
              ? <VersionList room={room} token={token} pipeline={pipeline} tick={tick} onChanged={onChanged} />
              : section === 'triggers'
                ? <TriggerList room={room} token={token} pipeline={pipeline} refreshTick={tick} onOpenRun={openRun} onOpenPipeline={openPipeline} />
                : <RunList room={room} token={token} pipeline={pipeline} refreshTick={tick} onOpen={openRun} />}
          </div>
          <div className="flex-shrink-0 overflow-auto rounded-xl p-2 self-start" style={{ border: '1px solid var(--border)', maxWidth: '100%' }}>
            <PipelineGraph spec={pipeline.spec} />
          </div>
        </div>
      )}
    </div>
  );
}

function VersionList({ room, token, pipeline, tick, onChanged }) {
  const [versions, setVersions] = useState(null);
  const [viewing, setViewing] = useState(null); // {version, spec}
  const [error, setError] = useState(null);

  useEffect(() => {
    let alive = true;
    pipelinesRequest(token, `/${room.id}/pipelines/${pipeline.id}/versions`).then(res => {
      if (!alive) return;
      if (res.ok) setVersions(res.data); else setError(responseErrors(res).message);
    });
    return () => { alive = false; };
  }, [room.id, token, pipeline.id, pipeline.current_version, tick]);

  const view = async (n) => {
    const res = await pipelinesRequest(token, `/${room.id}/pipelines/${pipeline.id}/versions/${n}`);
    if (res.ok) setViewing({ version: n, spec: res.data.spec }); else setError(responseErrors(res).message);
  };

  const rollback = async (n) => {
    if (!window.confirm(pt('rollbackConfirm', { n }))) return;
    const v = await pipelinesRequest(token, `/${room.id}/pipelines/${pipeline.id}/versions/${n}`);
    if (!v.ok) { setError(responseErrors(v).message); return; }
    const res = await pipelinesRequest(token, `/${room.id}/pipelines/${pipeline.id}`, { method: 'PATCH', body: { spec: v.data.spec } });
    if (!res.ok) {
      const info = responseErrors(res);
      setError([info.message, ...info.errors].join('\n'));
      return;
    }
    onChanged(res.data, pt('rolledBack', { n, m: res.data.current_version }));
  };

  if (error) return <pre className="text-xs whitespace-pre-wrap" style={{ color: '#f87171' }}>{error}</pre>;
  if (!versions) return <Loader2 size={14} className="animate-spin" style={{ color: 'var(--text-muted)' }} />;
  return (
    <div className="flex flex-col gap-1" data-testid="pipeline-versions">
      {versions.map(v => (
        <div key={v.version} className="flex items-center gap-2 px-3 py-2 rounded-lg text-xs" style={{ border: '1px solid var(--border)' }}>
          <span className="font-medium" style={{ color: 'var(--text-primary)' }}>{pt('version', { n: v.version })}</span>
          {v.current && <span className="text-[10px] px-1.5 rounded-full" style={{ color: '#22c55e', border: '1px solid #22c55e' }}>{pt('current')}</span>}
          <span style={{ color: 'var(--text-muted)' }}>{new Date(v.created_at).toLocaleString()}</span>
          <span className="flex-1" />
          <button type="button" className="underline text-[11px]" style={{ color: 'var(--text-secondary)' }} onClick={() => view(v.version)}>{pt('view')}</button>
          {!v.current && (
            <button type="button" className="underline text-[11px]" style={{ color: 'var(--accent)' }} onClick={() => rollback(v.version)}>{pt('rollback')}</button>
          )}
        </div>
      ))}
      {viewing && (
        <div className="rounded-xl p-3 mt-2 flex flex-col gap-2" style={{ border: '1px solid var(--border)', background: 'var(--bg-panel)' }} data-testid="pipeline-version-view">
          <div className="flex items-center">
            <span className="text-xs font-semibold flex-1" style={{ color: 'var(--text-primary)' }}>{pt('version', { n: viewing.version })}</span>
            <button type="button" aria-label={pt('close')} onClick={() => setViewing(null)} style={{ color: 'var(--text-muted)' }}><X size={12} /></button>
          </div>
          <div className="overflow-auto"><PipelineGraph spec={viewing.spec} /></div>
          <pre className="text-[10px] font-mono whitespace-pre-wrap max-h-80 overflow-auto p-2 rounded" style={{ background: 'var(--bg-base)', color: 'var(--text-secondary)' }}>
            {JSON.stringify(viewing.spec, null, 2)}
          </pre>
        </div>
      )}
    </div>
  );
}

/* ------------------------------------------------------------------------ */
/* Import                                                                    */
/* ------------------------------------------------------------------------ */

function ImportDialog({ room, token, agents, onClose, onImported }) {
  const [data, setData] = useState(null);
  const [name, setName] = useState('');
  const [roles, setRoles] = useState({});
  const [error, setError] = useState(null);
  const [busy, setBusy] = useState(false);
  const roomAgents = (agents || []).filter(a => !a.is_master);

  const onFile = async (file) => {
    setError(null); setData(null);
    if (!file) return;
    try {
      const parsed = JSON.parse(await file.text());
      if (!parsed || typeof parsed !== 'object' || !parsed.spec || typeof parsed.spec !== 'object') throw new Error('no "spec"');
      if (parsed.format && parsed.format !== 'legion.pipeline/v1') throw new Error(`format ${parsed.format}`);
      setData(parsed);
      setName(parsed.name || file.name.replace(/\.json$/i, ''));
      setRoles(Object.fromEntries(Object.keys(parsed.spec.roles || {}).map(r => [r, null])));
    } catch (e) {
      setError(pt('importBadFile', { error: e.message }));
    }
  };

  const submit = async () => {
    setBusy(true); setError(null);
    const res = await pipelinesRequest(token, `/${room.id}/pipelines/import`, {
      method: 'POST',
      body: { format: data.format, name: name.trim(), description: data.description || '', spec: data.spec, roles },
    });
    setBusy(false);
    if (res.ok) { onImported(res.data); return; }
    const info = responseErrors(res);
    setError([info.message, ...info.errors].join('\n'));
  };

  return (
    <div className="fixed inset-0 z-50 flex items-center justify-center p-4" style={{ background: 'rgba(0,0,0,0.5)' }}>
      <div role="dialog" aria-label={pt('importTitle')} className="w-full max-w-lg rounded-xl p-4 flex flex-col gap-3"
        style={{ background: 'var(--bg-panel)', border: '1px solid var(--border)' }}>
        <div className="flex items-center justify-between">
          <h3 className="text-sm font-semibold" style={{ color: 'var(--text-primary)' }}>{pt('importTitle')}</h3>
          <button type="button" onClick={onClose} aria-label={pt('close')} style={{ color: 'var(--text-muted)' }}><X size={14} /></button>
        </div>
        <label className="text-xs" style={{ color: 'var(--text-secondary)' }}>
          {pt('importFile')}
          <input type="file" accept="application/json,.json" className="block mt-1 text-xs" aria-label={pt('importFile')}
            onChange={(e) => onFile(e.target.files?.[0])} />
        </label>
        {data && (
          <>
            <input value={name} onChange={(e) => setName(e.target.value)} aria-label={pt('name')} className={inputCls} style={inputStyle} maxLength={120} />
            {Object.keys(roles).length > 0 && <p className="text-[11px]" style={{ color: 'var(--text-secondary)' }}>{pt('importBind')}</p>}
            {Object.keys(roles).map(r => (
              <div key={r} className="flex items-center gap-2">
                <span className="text-xs font-mono w-32 truncate" style={{ color: 'var(--text-primary)' }}>{r}</span>
                <select value={roles[r] || ''} aria-label={`${pt('role')} ${r}`} className={inputCls} style={inputStyle}
                  onChange={(e) => setRoles(m => ({ ...m, [r]: e.target.value || null }))}>
                  <option value="">{pt('unbound')}</option>
                  {roomAgents.map(a => <option key={a.id} value={a.id}>{a.name}</option>)}
                </select>
              </div>
            ))}
          </>
        )}
        {error && <pre className="text-[11px] whitespace-pre-wrap" style={{ color: '#f87171' }}>{error}</pre>}
        <div className="flex justify-end gap-2">
          <button type="button" onClick={onClose} className={btn} style={btnStyle}>{pt('cancel')}</button>
          <button type="button" onClick={submit} disabled={!data || busy || !name.trim()} className={btn}
            style={{ background: 'var(--accent)', color: '#fff', opacity: !data || busy || !name.trim() ? 0.6 : 1 }}>
            <Upload size={12} /> {busy ? pt('importing') : pt('import')}
          </button>
        </div>
      </div>
    </div>
  );
}
