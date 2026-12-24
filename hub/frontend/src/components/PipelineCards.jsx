/* Pipeline run cards in the room chat (internal design notes E5, R6).
 *
 * PIPELINE_RUN_STARTED       — one line: the run started.
 * PIPELINE_RUN_FINISHED      — the result: status, duration, cost, which nodes
 *                              failed and why; "Details" loads the run report
 *                              (a 2 KB preview per node) and, per node, the full
 *                              output from GET /tasks/{id}.
 * PIPELINE_RUN_REVIEW_OPENED — the run's one final review (E4): approve (merge
 *                              the run branch) or reject.
 *
 * PIPELINE_PROPOSED          — E7: a pipeline ChatMaster proposed. Nothing is
 *                              saved until the person binds the roles and
 *                              presses Save (POST …/pipelines/proposals/{id}/save).
 * PIPELINE_TRIGGER_PROPOSED  — a schedule, webhook or chain trigger ("after
 *                              pipeline A ends") ChatMaster proposed (or a
 *                              change of one); the person applies it (POST
 *                              …/pipelines/trigger-proposals/{id}/save). A new
 *                              webhook's key is shown once, from that response.
 *
 * Approval nodes use the ordinary CHECKPOINT_REQUEST card.
 */
import { useEffect, useState } from 'react';
import { OPEN_ROOM_TAB_EVENT, inputCls, inputStyle } from '../lib/pipelineUi';
import { pt } from '../lib/pipelinesI18n';
import { ruleSummary } from '../lib/scheduleRule';
import { specConditions } from '../lib/pipelineSpec';
import { PipelineGraph } from './PipelineGraph';
import { WebhookSecret } from './PipelineWebhooks';
import { Clock, Link2, Webhook, Workflow, CheckCircle, AlertTriangle, XCircle, Ban, ChevronDown, ChevronUp, GitMerge, Loader2 } from 'lucide-react';

export const PIPELINE_CARD_EVENTS = new Set([
  'PIPELINE_RUN_STARTED',
  'PIPELINE_RUN_FINISHED',
  'PIPELINE_RUN_REVIEW_OPENED',
  'PIPELINE_PROPOSED',
  'PIPELINE_TRIGGER_PROPOSED',
]);

const apiBase = () => import.meta.env.VITE_API_URL || '';

const STATUS_STYLE = {
  succeeded: { color: '#22c55e', bg: 'rgba(34,197,94,0.07)', border: 'rgba(34,197,94,0.35)', label: 'Succeeded', Icon: CheckCircle },
  partial: { color: '#f59e0b', bg: 'rgba(245,158,11,0.07)', border: 'rgba(245,158,11,0.35)', label: 'Partly done', Icon: AlertTriangle },
  failed: { color: '#ef4444', bg: 'rgba(239,68,68,0.07)', border: 'rgba(239,68,68,0.35)', label: 'Failed', Icon: XCircle },
  cancelled: { color: '#9ca3af', bg: 'rgba(156,163,175,0.07)', border: 'rgba(156,163,175,0.35)', label: 'Cancelled', Icon: Ban },
  skipped: { color: '#9ca3af', bg: 'rgba(156,163,175,0.07)', border: 'rgba(156,163,175,0.35)', label: 'Nothing to do', Icon: Ban },
};

const GIT_LABEL = {
  merged: 'merged into the working branch',
  empty: 'no file changes',
  kept: 'branch kept, not merged',
  unavailable: 'git was unavailable, branch left as it was',
};

function formatDuration(seconds) {
  if (seconds == null) return null;
  const s = Math.max(0, Math.round(seconds));
  if (s < 60) return `${s} s`;
  const m = Math.floor(s / 60);
  if (m < 60) return `${m} min ${s % 60} s`;
  const h = Math.floor(m / 60);
  return `${h} h ${m % 60} min`;
}

function formatCost(usd) {
  if (usd == null) return null;
  if (usd === 0) return '$0';
  return usd < 0.01 ? `$${usd.toFixed(4)}` : `$${usd.toFixed(2)}`;
}

function nodeLabel(row) {
  return row.item != null ? `${row.key} #${row.item + 1}` : row.key;
}

export function PipelineEventCard({ msg, token, roomId, onDone }) {
  if (msg.eventType === 'PIPELINE_RUN_STARTED') return <PipelineStartedLine msg={msg} />;
  if (msg.eventType === 'PIPELINE_RUN_FINISHED') return <PipelineFinishedCard msg={msg} token={token} roomId={roomId} />;
  if (msg.eventType === 'PIPELINE_PROPOSED') return <PipelineProposalCard msg={msg} token={token} roomId={roomId} />;
  if (msg.eventType === 'PIPELINE_TRIGGER_PROPOSED') return <TriggerProposalCard msg={msg} token={token} roomId={roomId} />;
  return <PipelineReviewCard msg={msg} token={token} roomId={roomId} onDone={onDone} />;
}

function PipelineStartedLine({ msg }) {
  const md = msg.metadata || {};
  return (
    <div className="flex justify-center my-2" data-testid="pipeline-started-card">
      <div className="flex items-center gap-2 px-3 py-1.5 rounded-lg text-[11px]"
        style={{ background: 'var(--bg-card)', border: '1px solid var(--border)', color: 'var(--text-secondary)' }}>
        <Workflow size={12} style={{ color: '#a78bfa' }} />
        <span>
          Pipeline <b style={{ color: 'var(--text-primary)' }}>{md.pipeline_name || 'run'}</b>
          {md.version != null && <span style={{ color: 'var(--text-muted)' }}> v{md.version}</span>} started
          {md.trigger_type && md.trigger_type !== 'manual' && (
            <span style={{ color: 'var(--text-muted)' }}> · {md.trigger_type === 'pipeline' ? pt('chainRunShort') : md.trigger_type}</span>
          )}
        </span>
        <span style={{ color: 'var(--text-muted)' }}>{msg.time}</span>
      </div>
    </div>
  );
}

function PipelineFinishedCard({ msg, token, roomId }) {
  const md = msg.metadata || {};
  const style = STATUS_STYLE[md.status] || STATUS_STYLE.failed;
  const { Icon } = style;
  const failures = md.failures || [];
  const counts = md.counts || {};
  const done = (counts.completed || 0) + (counts.approved || 0);
  const [open, setOpen] = useState(false);
  const [report, setReport] = useState(null);
  const [loadError, setLoadError] = useState(null);

  useEffect(() => {
    if (!open || report || !roomId || !md.pipeline_run_id) return undefined;
    let alive = true;
    fetch(`${apiBase()}/api/v1/rooms/${roomId}/pipeline-runs/${md.pipeline_run_id}`, {
      headers: { Authorization: `Bearer ${token}` },
    })
      .then(r => (r.ok ? r.json() : Promise.reject(new Error(`HTTP ${r.status}`))))
      .then(run => { if (alive) setReport(run.report || { nodes: [] }); })
      .catch(e => { if (alive) setLoadError(e.message || 'Error'); });
    return () => { alive = false; };
  }, [open, report, roomId, token, md.pipeline_run_id]);

  const facts = [
    formatDuration(md.duration_s),
    md.cost_usd != null ? formatCost(md.cost_usd) : null,
    md.node_count ? `${done}/${md.node_count} nodes done` : null,
    md.git_status ? GIT_LABEL[md.git_status] || md.git_status : null,
  ].filter(Boolean);

  return (
    <div className="flex justify-center my-3">
      <div data-testid="pipeline-finished-card"
        className="flex flex-col gap-2 px-4 py-3 rounded-xl text-xs max-w-lg w-full"
        style={{ background: style.bg, border: `1px solid ${style.border}` }}>
        <div className="flex items-start gap-2.5">
          <Icon size={14} style={{ color: style.color, flexShrink: 0, marginTop: 1 }} />
          <div className="flex-1 min-w-0">
            <span className="font-semibold" style={{ color: style.color }}>Pipeline {style.label.toLowerCase()}</span>
            <p className="mt-0.5 leading-snug font-medium" style={{ color: 'var(--text-primary)' }}>
              {md.pipeline_name || 'Pipeline run'}
              {md.version != null && <span style={{ color: 'var(--text-muted)' }}> v{md.version}</span>}
            </p>
            {facts.length > 0 && (
              <p className="mt-0.5 text-[11px]" style={{ color: 'var(--text-secondary)' }}>{facts.join(' · ')}</p>
            )}
          </div>
          <span style={{ color: 'var(--text-muted)', flexShrink: 0 }}>{msg.time}</span>
        </div>

        {failures.length > 0 && (
          <div className="flex flex-col gap-0.5" data-testid="pipeline-failures">
            {failures.map((f, i) => (
              <p key={`${f.key}-${f.item}-${i}`} className="text-[11px]" style={{ color: 'var(--text-secondary)' }}>
                <span className="font-mono" style={{ color: 'var(--text-primary)' }}>{nodeLabel(f)}</span>
                {' — '}{f.status}{f.reason ? ` (${f.reason})` : ''}
              </p>
            ))}
            {md.failures_total > failures.length && (
              <p className="text-[10px]" style={{ color: 'var(--text-muted)' }}>
                and {md.failures_total - failures.length} more
              </p>
            )}
          </div>
        )}
        {md.error && (
          <p className="text-[11px] leading-snug" style={{ color: style.color }}>{md.error}</p>
        )}

        {md.pipeline_run_id && roomId && (
          <div className="flex items-center gap-3">
            <button onClick={() => setOpen(v => !v)} className="text-[10px] flex items-center gap-1"
              style={{ color: 'var(--text-muted)' }} data-testid="pipeline-details-toggle">
              {open ? <ChevronUp size={11} /> : <ChevronDown size={11} />} details
            </button>
            {md.pipeline_id && (
              <button className="text-[10px] underline" style={{ color: 'var(--text-muted)' }} data-testid="pipeline-open-tab"
                onClick={() => window.dispatchEvent(new CustomEvent(OPEN_ROOM_TAB_EVENT, {
                  detail: { tab: 'pipelines', pipelineId: md.pipeline_id, runId: md.pipeline_run_id },
                }))}>
                open in Pipelines
              </button>
            )}
          </div>
        )}
        {open && (
          <div className="flex flex-col gap-1 rounded-lg p-2" style={{ background: 'var(--bg-card)' }}>
            {loadError && <p className="text-[10px]" style={{ color: '#f87171' }}>Could not load the report: {loadError}</p>}
            {!report && !loadError && <Loader2 size={12} className="animate-spin" style={{ color: 'var(--text-muted)' }} />}
            {report && (report.nodes || []).length === 0 && (
              <p className="text-[10px]" style={{ color: 'var(--text-muted)' }}>No nodes ran.</p>
            )}
            {report && (report.nodes || []).map((row, i) => (
              <ReportRow key={`${row.key}-${row.item}-${i}`} row={row} token={token} roomId={roomId} />
            ))}
          </div>
        )}
      </div>
    </div>
  );
}

function ReportRow({ row, token, roomId }) {
  const [full, setFull] = useState(null);
  const [loading, setLoading] = useState(false);
  const ok = row.status === 'completed' || row.status === 'approved';
  const facts = [
    row.attempts > 1 ? `${row.attempts} attempts` : null,
    formatDuration(row.duration_s),
    row.cost_usd ? formatCost(row.cost_usd) : null,
  ].filter(Boolean);

  const loadFull = async () => {
    if (!row.task_id || loading) return;
    setLoading(true);
    try {
      const r = await fetch(`${apiBase()}/api/v1/rooms/${roomId}/tasks/${row.task_id}`, {
        headers: { Authorization: `Bearer ${token}` },
      });
      const task = r.ok ? await r.json() : null;
      setFull(JSON.stringify(task?.output ?? null, null, 2));
    } catch {
      setFull('—');
    } finally {
      setLoading(false);
    }
  };

  return (
    <div className="text-[10px] flex flex-col gap-0.5" data-testid="pipeline-report-row">
      <div className="flex items-baseline gap-2">
        <span className="font-mono" style={{ color: 'var(--text-primary)' }}>{nodeLabel(row)}</span>
        <span style={{ color: ok ? '#22c55e' : 'var(--text-secondary)' }}>
          {row.status}{row.reason ? ` (${row.reason})` : ''}
        </span>
        {facts.length > 0 && <span style={{ color: 'var(--text-muted)' }}>{facts.join(' · ')}</span>}
      </div>
      {row.output_preview && !full && (
        <pre className="whitespace-pre-wrap break-all font-mono" style={{ color: 'var(--text-secondary)' }}>
          {row.output_preview}
        </pre>
      )}
      {row.output_truncated && !full && (
        <button onClick={loadFull} className="self-start underline" style={{ color: 'var(--text-muted)' }}>
          {loading ? 'loading…' : 'full output'}
        </button>
      )}
      {full && (
        <pre className="whitespace-pre-wrap break-all font-mono max-h-64 overflow-auto" style={{ color: 'var(--text-secondary)' }}>
          {full}
        </pre>
      )}
    </div>
  );
}

function PipelineReviewCard({ msg, token, roomId, onDone }) {
  const md = msg.metadata || {};
  const runId = md.pipeline_run_id;
  const [resolved, setResolved] = useState(null); // 'approve' | 'reject' | status text
  const [pending, setPending] = useState(false);
  const [error, setError] = useState(null);
  const [needsForce, setNeedsForce] = useState(md.ci_status !== 'passed');
  const [showDiff, setShowDiff] = useState(false);

  // The review may have been decided elsewhere (another tab, the API).
  useEffect(() => {
    if (!roomId || !runId || resolved) return undefined;
    let alive = true;
    fetch(`${apiBase()}/api/v1/rooms/${roomId}/pipeline-runs/${runId}`, {
      headers: { Authorization: `Bearer ${token}` },
    })
      .then(r => (r.ok ? r.json() : null))
      .then(run => {
        if (!alive || !run) return;
        if (run.status !== 'waiting_review') {
          setResolved(run.review?.decision || run.status);
        } else if (run.review?.ci_status === 'passed' || run.review?.conflict) {
          setNeedsForce(false);
        }
      })
      .catch(() => {});
    return () => { alive = false; };
  }, [roomId, runId, token, resolved]);

  const decide = async (decision, force = false) => {
    if (pending || resolved || !roomId || !runId) return;
    setPending(true); setError(null);
    try {
      const r = await fetch(`${apiBase()}/api/v1/rooms/${roomId}/pipeline-runs/${runId}/review`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', Authorization: `Bearer ${token}` },
        body: JSON.stringify({ decision, force }),
      });
      const data = await r.json().catch(() => ({}));
      if (r.ok) {
        setResolved(decision);
        onDone?.();
      } else {
        const detail = data.detail;
        if (detail?.code === 'ci_not_passed' || detail?.code === 'checks_running') setNeedsForce(true);
        setError(typeof detail === 'object' ? detail.message || detail.code : String(detail || `HTTP ${r.status}`));
      }
    } catch (e) {
      setError(e.message || 'Error');
    } finally {
      setPending(false);
    }
  };

  const btn = (bg, color, border) => ({
    background: bg, color, border: `1px solid ${border}`,
    opacity: pending ? 0.6 : 1, cursor: pending ? 'wait' : 'pointer',
  });
  const ci = md.ci_status;

  return (
    <div className="flex justify-center my-3">
      <div data-testid="pipeline-review-card"
        className="flex flex-col gap-2.5 px-4 py-3 rounded-xl text-xs max-w-lg w-full"
        style={{ background: 'rgba(167,139,250,0.07)', border: '1px solid rgba(167,139,250,0.35)' }}>
        <div className="flex items-start gap-2.5">
          <GitMerge size={14} style={{ color: '#a78bfa', flexShrink: 0, marginTop: 1 }} />
          <div className="flex-1 min-w-0">
            <span className="font-semibold" style={{ color: '#a78bfa' }}>Pipeline review</span>
            <p className="mt-0.5 leading-snug font-medium" style={{ color: 'var(--text-primary)' }}>
              {md.pipeline_name || 'Pipeline run'} is done{md.outcome ? ` (${md.outcome})` : ''}
            </p>
            <p className="mt-0.5 text-[11px]" style={{ color: 'var(--text-secondary)' }}>
              Merge <span className="font-mono">{md.branch}</span> into <span className="font-mono">{md.target}</span>?
              {' '}Checks: <span style={{ color: ci === 'passed' ? '#22c55e' : ci === 'failed' ? '#ef4444' : 'var(--text-muted)' }}>
                {ci || 'did not run'}
              </span>
            </p>
          </div>
          <span style={{ color: 'var(--text-muted)', flexShrink: 0 }}>{msg.time}</span>
        </div>

        {md.diff_stat && (
          <>
            <button onClick={() => setShowDiff(v => !v)} className="self-start text-[10px] flex items-center gap-1"
              style={{ color: 'var(--text-muted)' }}>
              {showDiff ? <ChevronUp size={11} /> : <ChevronDown size={11} />} changes
            </button>
            {showDiff && (
              <pre className="text-[10px] whitespace-pre-wrap font-mono rounded-lg p-2 max-h-48 overflow-auto"
                style={{ background: 'var(--bg-card)', color: 'var(--text-secondary)' }}>{md.diff_stat}</pre>
            )}
          </>
        )}

        {resolved ? (
          <p className="text-[11px]" data-testid="pipeline-review-resolved" style={{ color: 'var(--text-muted)' }}>
            {resolved === 'approve' ? '✓ Approved and merged' : resolved === 'reject' ? '✗ Rejected, the branch was kept' : `Resolved: ${resolved}`}
          </p>
        ) : (
          <div className="flex flex-wrap gap-2">
            {needsForce ? (
              <button disabled={pending} onClick={() => decide('approve', true)}
                className="px-3 py-1 rounded-lg" style={btn('rgba(245,158,11,0.12)', '#f59e0b', 'rgba(245,158,11,0.4)')}>
                Merge anyway
              </button>
            ) : (
              <button disabled={pending} onClick={() => decide('approve')}
                className="px-3 py-1 rounded-lg" style={btn('rgba(34,197,94,0.12)', '#22c55e', 'rgba(34,197,94,0.4)')}>
                Approve and merge
              </button>
            )}
            <button disabled={pending} onClick={() => decide('reject')}
              className="px-3 py-1 rounded-lg" style={btn('transparent', 'var(--text-secondary)', 'var(--border)')}>
              Reject
            </button>
          </div>
        )}
        {error && <p className="text-[11px]" style={{ color: '#f87171' }}>{error}</p>}
      </div>
    </div>
  );
}

function openPipeline(pipelineId) {
  window.dispatchEvent(new CustomEvent(OPEN_ROOM_TAB_EVENT, { detail: { tab: 'pipelines', pipelineId } }));
}

function PipelineProposalCard({ msg, token, roomId }) {
  const md = msg.metadata || {};
  const spec = md.spec || { nodes: [] };
  const roleKeys = Object.keys(spec.roles || {}).sort();
  const [name, setName] = useState(md.name || '');
  const [roles, setRoles] = useState(() => ({ ...(md.roles || {}) }));
  const [agents, setAgents] = useState([]);
  const [showGraph, setShowGraph] = useState(false);
  const [pending, setPending] = useState(false);
  const [error, setError] = useState(null);
  const [errors, setErrors] = useState([]);
  const [stale, setStale] = useState(false);
  const [resolved, setResolved] = useState(
    md.status && md.status !== 'pending'
      ? { status: md.status, pipelineId: md.saved_pipeline_id, version: md.saved_version }
      : null,
  );

  useEffect(() => {
    if (resolved || !roomId) return undefined;
    let alive = true;
    fetch(`${apiBase()}/api/v1/rooms/${roomId}/members`, { headers: { Authorization: `Bearer ${token}` } })
      .then(r => (r.ok ? r.json() : null))
      .then(d => { if (alive && d) setAgents((d.agents || []).filter(a => !a.is_master)); })
      .catch(() => {});
    return () => { alive = false; };
  }, [roomId, token, resolved]);

  const nodeCount = (spec.nodes || []).reduce((n, node) => n + 1 + ((node.nodes || []).length), 0);
  const conditions = Array.isArray(md.conditions) ? md.conditions : specConditions(spec);
  const unbound = roleKeys.filter(r => !roles[r]);

  const call = async (action, body) => {
    if (pending || !roomId) return;
    setPending(true); setError(null); setErrors([]);
    try {
      const r = await fetch(`${apiBase()}/api/v1/rooms/${roomId}/pipelines/proposals/${msg.id}/${action}`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', Authorization: `Bearer ${token}` },
        body: JSON.stringify(body || {}),
      });
      const data = await r.json().catch(() => ({}));
      if (r.ok) {
        setResolved(action === 'save'
          ? { status: 'saved', pipelineId: data.id, version: data.current_version }
          : { status: 'dismissed' });
        return;
      }
      const detail = data.detail;
      if (r.status === 409 && detail?.code === 'stale') {
        setStale(true);
        setError(detail.message);
      } else if (r.status === 409 && String(detail?.code || '').startsWith('already_')) {
        setResolved({ status: detail.code.slice('already_'.length), pipelineId: detail.pipeline_id, version: detail.version });
      } else {
        setError(typeof detail === 'object' ? detail?.message || `HTTP ${r.status}` : String(detail || `HTTP ${r.status}`));
        if (Array.isArray(detail?.errors)) setErrors(detail.errors);
      }
    } catch (e) {
      setError(e.message || 'Error');
    } finally {
      setPending(false);
    }
  };

  const save = (force = false) => call('save', {
    name: name.trim() || undefined,
    roles: Object.fromEntries(roleKeys.map(r => [r, roles[r] || null])),
    force,
  });

  const btn = (bg, color, border) => ({
    background: bg, color, border: `1px solid ${border}`,
    opacity: pending ? 0.6 : 1, cursor: pending ? 'wait' : 'pointer',
  });

  return (
    <div className="flex justify-center my-3">
      <div data-testid="pipeline-proposal-card"
        className="flex flex-col gap-2.5 px-4 py-3 rounded-xl text-xs max-w-lg w-full"
        style={{ background: 'rgba(167,139,250,0.07)', border: '1px solid rgba(167,139,250,0.35)' }}>
        <div className="flex items-start gap-2.5">
          <Workflow size={14} style={{ color: '#a78bfa', flexShrink: 0, marginTop: 1 }} />
          <div className="flex-1 min-w-0">
            <span className="font-semibold" style={{ color: '#a78bfa' }}>{pt('proposalTitle')}</span>
            <p className="mt-0.5 leading-snug font-medium" style={{ color: 'var(--text-primary)' }}>{md.name}</p>
            <p className="mt-0.5 text-[11px]" style={{ color: 'var(--text-secondary)' }}>
              {md.pipeline_id
                ? pt('proposalChange', { name: md.name, version: (md.base_version || 0) + 1 })
                : pt('proposalNew')}
              {' · '}{nodeCount === 1 ? pt('proposalStepCountOne') : pt('proposalStepCount', { count: nodeCount })}
            </p>
            {md.description && (
              <p className="mt-1 text-[11px] leading-snug" style={{ color: 'var(--text-secondary)' }}>{md.description}</p>
            )}
          </div>
          <span style={{ color: 'var(--text-muted)', flexShrink: 0 }}>{msg.time}</span>
        </div>

        <button onClick={() => setShowGraph(v => !v)} className="self-start text-[10px] flex items-center gap-1"
          style={{ color: 'var(--text-muted)' }} data-testid="pipeline-proposal-graph-toggle">
          {showGraph ? <ChevronUp size={11} /> : <ChevronDown size={11} />} {pt('proposalSteps')}
        </button>
        {showGraph && (
          <div className="rounded-lg p-1 overflow-auto max-h-80" style={{ background: 'var(--bg-card)' }}>
            <PipelineGraph spec={spec} />
          </div>
        )}

        {conditions.length > 0 && (
          <div className="flex flex-col gap-0.5" data-testid="pipeline-proposal-conditions">
            <span className="text-[10px] font-semibold" style={{ color: 'var(--text-secondary)' }}>{pt('proposalConditions')}</span>
            {conditions.map((c, i) => (
              <p key={i} className="text-[10px] font-mono" style={{ color: 'var(--text-secondary)' }}>
                {c.node} — <span style={{ color: '#f59e0b' }}>{pt('whenBadge', { when: c.when })}</span>
              </p>
            ))}
          </div>
        )}

        {(md.warnings || []).length > 0 && (
          <div className="flex flex-col gap-0.5" data-testid="pipeline-proposal-warnings">
            <span className="text-[10px] font-semibold" style={{ color: '#f59e0b' }}>{pt('proposalWarnings')}</span>
            {md.warnings.map((w, i) => (
              <p key={i} className="text-[10px]" style={{ color: 'var(--text-secondary)' }}>{w}</p>
            ))}
          </div>
        )}

        {resolved ? (
          <div className="flex items-center gap-3 text-[11px]" data-testid="pipeline-proposal-resolved">
            <span style={{ color: 'var(--text-muted)' }}>
              {resolved.status === 'saved' ? pt('proposalSaved', { version: resolved.version ?? '' }) : pt('proposalDismissed')}
            </span>
            {resolved.status === 'saved' && resolved.pipelineId && (
              <button className="text-[10px] underline" style={{ color: 'var(--text-muted)' }}
                data-testid="pipeline-proposal-open" onClick={() => openPipeline(resolved.pipelineId)}>
                {pt('proposalOpen')}
              </button>
            )}
          </div>
        ) : (
          <>
            {!md.pipeline_id && (
              <label className="flex flex-col gap-1">
                <span className="text-[10px]" style={{ color: 'var(--text-muted)' }}>{pt('proposalName')}</span>
                <input value={name} onChange={e => setName(e.target.value)} maxLength={120}
                  className={inputCls} style={inputStyle} data-testid="pipeline-proposal-name" />
              </label>
            )}
            {roleKeys.length > 0 && (
              <div className="flex flex-col gap-1">
                <span className="text-[10px]" style={{ color: 'var(--text-muted)' }}>{pt('proposalRoles')}</span>
                {roleKeys.map(role => (
                  <label key={role} className="flex items-center gap-2">
                    <span className="font-mono w-28 truncate" style={{ color: 'var(--text-primary)' }}
                      title={spec.roles?.[role]?.description || role}>{role}</span>
                    <select value={roles[role] || ''} onChange={e => setRoles(v => ({ ...v, [role]: e.target.value || null }))}
                      className={inputCls} style={inputStyle} data-testid={`pipeline-proposal-role-${role}`}>
                      <option value="">{pt('proposalRoleNone')}</option>
                      {agents.map(a => <option key={a.id} value={a.id}>{a.name}</option>)}
                      {roles[role] && !agents.some(a => a.id === roles[role]) && (
                        <option value={roles[role]}>{roles[role].slice(0, 8)}</option>
                      )}
                    </select>
                  </label>
                ))}
                {unbound.length > 0 && (
                  <p className="text-[10px]" style={{ color: 'var(--text-muted)' }}>{pt('proposalUnbound')}</p>
                )}
              </div>
            )}
            <div className="flex flex-wrap gap-2">
              {stale ? (
                <button disabled={pending} onClick={() => save(true)} data-testid="pipeline-proposal-save-anyway"
                  className="px-3 py-1 rounded-lg" style={btn('rgba(245,158,11,0.12)', '#f59e0b', 'rgba(245,158,11,0.4)')}>
                  {pt('proposalSaveAnyway')}
                </button>
              ) : (
                <button disabled={pending || (!md.pipeline_id && !name.trim())} onClick={() => save(false)}
                  data-testid="pipeline-proposal-save"
                  className="px-3 py-1 rounded-lg" style={btn('rgba(34,197,94,0.12)', '#22c55e', 'rgba(34,197,94,0.4)')}>
                  {pt('proposalSave')}
                </button>
              )}
              <button disabled={pending} onClick={() => call('dismiss')} data-testid="pipeline-proposal-dismiss"
                className="px-3 py-1 rounded-lg" style={btn('transparent', 'var(--text-secondary)', 'var(--border)')}>
                {pt('proposalDismiss')}
              </button>
            </div>
          </>
        )}
        {error && <p className="text-[11px]" style={{ color: '#f87171' }}>{error}</p>}
        {errors.map((e, i) => <p key={i} className="text-[10px]" style={{ color: '#f87171' }}>{e}</p>)}
      </div>
    </div>
  );
}

function fireTimeIn(iso, tz) {
  try {
    return new Date(iso).toLocaleString(undefined, {
      timeZone: tz || 'UTC', weekday: 'short', month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit',
    });
  } catch {
    return new Date(iso).toLocaleString();
  }
}

function changeText(key, value, chain = null) {
  if (key === 'source_pipeline_id') return `${pt('chainSource')}: ${chain?.source_pipeline_name || value}`;
  if (key === 'statuses') return `${pt('chainStatuses')}: ${(value || []).map(s => pt(`status_${s}`)).join(', ')}`;
  if (key === 'enabled') return value ? pt('triggerProposalTurnOn') : pt('triggerProposalTurnOff');
  if (key === 'filters') {
    return `${pt('webhookFilters')}: ${(value || []).map(f => `${f.path} ${f.op}${f.op === 'exists' ? '' : ` ${JSON.stringify(f.value)}`}`).join(' AND ') || '—'}`;
  }
  if (key === 'input_map') {
    return `${chain ? pt('chainInputMap') : pt('webhookInputMap')}: ${Object.entries(value || {}).map(([k, v]) => `${k} ← ${v}`).join(', ') || '—'}`;
  }
  if (key === 'cron') return `${pt('scheduleCron').split(' (')[0]}: ${value}`;
  if (key === 'rule') return `${pt('scheduleCron').split(' (')[0]}: ${ruleSummary(value)}`;
  if (key === 'input') return `${pt('scheduleInput')}: ${JSON.stringify(value)}`;
  if (key === 'auth') return `${pt('webhookAuth')}: ${pt(`webhookAuth_${value}`)}`;
  if (key === 'idempotency_path') return `${pt('webhookIdemShort')}: ${value || '—'}`;
  if (key === 'max_runs_per_hour') return pt('webhookLimitShort', { n: value });
  return `${key}: ${JSON.stringify(value)}`;
}

function TriggerProposalCard({ msg, token, roomId }) {
  const md = msg.metadata || {};
  const isCron = md.type === 'cron';
  const isChain = md.type === 'pipeline_finished';
  const isUpdate = md.action === 'update';
  const changes = md.changes || {};
  const [pending, setPending] = useState(false);
  const [error, setError] = useState(null);
  const [errors, setErrors] = useState([]);
  const [created, setCreated] = useState(null); // the API's trigger, with the key for a new webhook
  const [resolved, setResolved] = useState(md.status && md.status !== 'pending' ? md.status : null);

  const call = async (action) => {
    if (pending || !roomId) return;
    setPending(true); setError(null); setErrors([]);
    try {
      const r = await fetch(`${apiBase()}/api/v1/rooms/${roomId}/pipelines/trigger-proposals/${msg.id}/${action}`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', Authorization: `Bearer ${token}` },
        body: '{}',
      });
      const data = await r.json().catch(() => ({}));
      if (r.ok) {
        setResolved(action === 'save' ? 'saved' : 'dismissed');
        if (action === 'save') setCreated(data);
        return;
      }
      const detail = data.detail;
      if (r.status === 409 && String(detail?.code || '').startsWith('already_')) {
        setResolved(detail.code.slice('already_'.length));
      } else {
        setError(typeof detail === 'object' ? detail?.message || `HTTP ${r.status}` : String(detail || `HTTP ${r.status}`));
        if (Array.isArray(detail?.errors)) setErrors(detail.errors);
      }
    } catch (e) {
      setError(e.message || 'Error');
    } finally {
      setPending(false);
    }
  };

  const Icon = isCron ? Clock : isChain ? Link2 : Webhook;
  const kind = isCron ? 'Schedule' : isChain ? 'Chain' : 'Webhook';
  const title = pt(`triggerProposal${isUpdate ? 'Change' : 'New'}${kind}`);
  const webhook = md.webhook || {};
  const chain = md.chain || {};
  const rows = isUpdate
    ? Object.entries(changes).map(([k, v]) => changeText(k, v, isChain ? chain : null))
    : isChain
      ? [
        `${pt('chainAfter')} ${chain.source_pipeline_name || chain.source_pipeline_id} ${pt('chainEnds', { statuses: (chain.statuses || ['succeeded']).map(s => pt(`status_${s}`)).join(', ') })}`,
        ...(chain.filters?.length ? [changeText('filters', chain.filters)] : []),
        ...(Object.keys(chain.input_map || {}).length ? [changeText('input_map', chain.input_map, chain)] : []),
        ...(chain.input && Object.keys(chain.input).length ? [changeText('input', chain.input)] : []),
        changeText('max_runs_per_hour', chain.max_runs_per_hour),
        ...(changes.enabled === false ? [changeText('enabled', false)] : []),
      ]
    : isCron
      ? [md.rule ? changeText('rule', md.rule) : changeText('cron', md.cron), changeText('input', changes.input ?? {}), ...(changes.enabled === false ? [changeText('enabled', false)] : [])]
      : [
        changeText('auth', webhook.auth),
        ...(webhook.filters?.length ? [changeText('filters', webhook.filters)] : []),
        ...(Object.keys(webhook.input_map || {}).length ? [changeText('input_map', webhook.input_map)] : []),
        ...(webhook.input && Object.keys(webhook.input).length ? [changeText('input', webhook.input)] : []),
        changeText('idempotency_path', webhook.idempotency_path),
        changeText('max_runs_per_hour', webhook.max_runs_per_hour),
      ];
  const btn = (bg, color, border) => ({
    background: bg, color, border: `1px solid ${border}`,
    opacity: pending ? 0.6 : 1, cursor: pending ? 'wait' : 'pointer',
  });

  return (
    <div className="flex justify-center my-3">
      <div data-testid="pipeline-trigger-proposal-card"
        className="flex flex-col gap-2 px-4 py-3 rounded-xl text-xs max-w-lg w-full"
        style={{ background: 'rgba(167,139,250,0.07)', border: '1px solid rgba(167,139,250,0.35)' }}>
        <div className="flex items-start gap-2.5">
          <Icon size={14} style={{ color: '#a78bfa', flexShrink: 0, marginTop: 1 }} />
          <div className="flex-1 min-w-0">
            <span className="font-semibold" style={{ color: '#a78bfa' }}>{title}</span>
            <p className="mt-0.5 leading-snug font-medium" style={{ color: 'var(--text-primary)' }}>{md.pipeline_name}</p>
            {md.note && <p className="mt-0.5 text-[11px] leading-snug" style={{ color: 'var(--text-secondary)' }}>{md.note}</p>}
          </div>
          <span style={{ color: 'var(--text-muted)', flexShrink: 0 }}>{msg.time}</span>
        </div>
        <div className="flex flex-col gap-0.5 font-mono text-[10px]" style={{ color: 'var(--text-secondary)' }} data-testid="pipeline-trigger-proposal-details">
          {rows.map((r, i) => <p key={i} className="break-words">{r}</p>)}
        </div>
        {isCron && (md.next_fires || []).length > 0 && (
          <p className="text-[10px]" style={{ color: 'var(--text-secondary)' }} data-testid="pipeline-trigger-proposal-next">
            {pt('scheduleNextIn', { tz: md.timezone })} {md.next_fires.slice(0, 3).map(t => fireTimeIn(t, md.timezone)).join(' · ')}
          </p>
        )}
        {!isUpdate && <p className="text-[10px]" style={{ color: 'var(--text-muted)' }}>{pt('triggerProposalPaid')}</p>}

        {created?.secret && <WebhookSecret trigger={created} secret={created.secret} onClose={() => setCreated(c => ({ ...c, secret: null }))} />}
        {resolved ? (
          <div className="flex items-center gap-3 text-[11px]" data-testid="pipeline-trigger-proposal-resolved">
            <span style={{ color: 'var(--text-muted)' }}>
              {resolved === 'saved' ? (isUpdate ? pt('triggerProposalApplied') : pt('triggerProposalCreated')) : pt('proposalDismissed')}
            </span>
            {resolved === 'saved' && md.pipeline_id && (
              <button className="text-[10px] underline" style={{ color: 'var(--text-muted)' }} onClick={() => openPipeline(md.pipeline_id)}>
                {pt('proposalOpen')}
              </button>
            )}
          </div>
        ) : (
          <div className="flex flex-wrap gap-2">
            <button disabled={pending} onClick={() => call('save')} data-testid="pipeline-trigger-proposal-save"
              className="px-3 py-1 rounded-lg" style={btn('rgba(34,197,94,0.12)', '#22c55e', 'rgba(34,197,94,0.4)')}>
              {isUpdate ? pt('triggerProposalApply') : pt('triggerProposalCreate')}
            </button>
            <button disabled={pending} onClick={() => call('dismiss')} data-testid="pipeline-trigger-proposal-dismiss"
              className="px-3 py-1 rounded-lg" style={btn('transparent', 'var(--text-secondary)', 'var(--border)')}>
              {pt('proposalDismiss')}
            </button>
          </div>
        )}
        {error && <p className="text-[11px]" style={{ color: '#f87171' }}>{error}</p>}
        {errors.map((e, i) => <p key={i} className="text-[10px]" style={{ color: '#f87171' }}>{e}</p>)}
      </div>
    </div>
  );
}
