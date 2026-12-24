import { useState } from 'react';
import ReactMarkdown from 'react-markdown';
import remarkGfm from 'remark-gfm';
import { ClipboardList, ChevronDown, ChevronUp, GitBranch, CheckCircle, XCircle, Pencil, AlertTriangle } from 'lucide-react';
import { OPEN_ROOM_TAB_EVENT } from '../lib/pipelineUi';
import { tp, proposalStatus, readProposalApiError } from '../lib/taskProposal';

const ACCENT = '#14b8a6';

/**
 * Card of a `propose_task` draft (internal design notes, E3):
 * the spec, then Approve / Revise / Reject. The task is created only by Approve.
 */
export function TaskProposalCard({ msg, token }) {
  const md = msg.metadata || {};
  const spec = md.spec || {};
  const criteria = Array.isArray(spec.acceptance_criteria) ? spec.acceptance_criteria : [];
  const base = `/api/v1/chat/sessions/${md.session_id}/task_proposals/${md.proposal_id}`;

  const [local, setLocal] = useState(null); // resolution learned from our own click
  const [pending, setPending] = useState(false);
  const [error, setError] = useState(null);
  const [contextOpen, setContextOpen] = useState(false);
  const [revising, setRevising] = useState(false);
  const [revisionText, setRevisionText] = useState('');
  const [revisionSent, setRevisionSent] = useState(false);

  const status = proposalStatus(md, local);
  const resolution = md.proposal_resolution || local || {};
  const isPending = status === 'pending';

  const post = async (action, body) => {
    setPending(true);
    setError(null);
    try {
      const response = await fetch(`${base}/${action}`, {
        method: 'POST',
        headers: { Authorization: `Bearer ${token}`, 'Content-Type': 'application/json' },
        body: body ? JSON.stringify(body) : undefined,
      });
      if (!response.ok) {
        const apiError = await readProposalApiError(response);
        if (apiError.status) setLocal({ status: apiError.status });
        else setError(apiError.message);
        return null;
      }
      return await response.json().catch(() => ({}));
    } catch (requestError) {
      setError(requestError?.message || tp('networkError'));
      return null;
    } finally {
      setPending(false);
    }
  };

  const doApprove = async () => {
    if (pending || !isPending) return;
    const data = await post('approve');
    if (data) {
      setLocal({
        status: 'approved',
        task_id: data.task_id || null,
        dispatch: data.dispatch || null,
        dispatch_error: data.dispatch_error || null,
      });
      setRevising(false);
    }
  };

  const doReject = async () => {
    if (pending || !isPending) return;
    const data = await post('reject');
    if (data) {
      setLocal({ status: 'rejected' });
      setRevising(false);
    }
  };

  const doRevise = async () => {
    const text = revisionText.trim();
    if (pending || !isPending || !text) return;
    const data = await post('edit', { text });
    if (data) {
      setRevising(false);
      setRevisionText('');
      setRevisionSent(true);
    }
  };

  const btnStyle = (background, color, border) => ({
    background,
    color,
    border: `1px solid ${border}`,
    opacity: pending ? 0.6 : 1,
    cursor: pending ? 'wait' : 'pointer',
  });

  const muted = !isPending && status !== 'approved';

  return (
    <div className="flex justify-center my-3">
      <div
        data-testid="task-proposal-card"
        data-proposal-id={md.proposal_id}
        data-status={status}
        className="flex flex-col gap-3 px-4 py-3 rounded-xl text-xs max-w-2xl w-full"
        style={{
          background: 'rgba(20,184,166,0.06)',
          border: '1px solid rgba(20,184,166,0.35)',
          opacity: muted ? 0.65 : 1,
        }}
      >
        <div className="flex items-start gap-2.5">
          <ClipboardList size={15} style={{ color: ACCENT, flexShrink: 0, marginTop: 1 }} />
          <div className="flex-1 min-w-0">
            <div className="flex flex-wrap items-center gap-1.5">
              <span className="font-semibold" style={{ color: ACCENT }}>{tp('heading')}</span>
              {md.revision > 1 && (
                <span className="px-1.5 py-0.5 rounded" style={{ background: 'rgba(20,184,166,0.14)', color: ACCENT }}>
                  {tp('revision', { n: md.revision })}
                </span>
              )}
            </div>
            {isPending && (
              <p className="mt-0.5 leading-snug" style={{ color: 'var(--text-secondary)' }}>{tp('subheading')}</p>
            )}
          </div>
          <span style={{ color: 'var(--text-muted)', flexShrink: 0 }}>{msg.time}</span>
        </div>

        <div className="pl-7 flex flex-col gap-2">
          <div className="text-sm font-semibold" style={{ color: 'var(--text-primary)' }} data-testid="task-proposal-title">
            {spec.title}
          </div>

          {spec.problem && (
            <div>
              <div className="font-semibold mb-0.5" style={{ color: 'var(--text-secondary)' }}>{tp('problem')}</div>
              <div className="markdown-body leading-relaxed" style={{ color: 'var(--text-primary)' }}>
                <ReactMarkdown remarkPlugins={[remarkGfm]}>{spec.problem}</ReactMarkdown>
              </div>
            </div>
          )}

          {spec.context && (
            <div>
              <button
                type="button"
                onClick={() => setContextOpen(v => !v)}
                className="flex items-center gap-1 font-semibold"
                style={{ color: 'var(--text-secondary)' }}
                data-testid="task-proposal-context-toggle"
              >
                {contextOpen ? <ChevronUp size={12} /> : <ChevronDown size={12} />}
                {contextOpen ? tp('hideContext') : tp('showContext')}
              </button>
              {contextOpen && (
                <div className="markdown-body mt-1 leading-relaxed" style={{ color: 'var(--text-primary)' }} data-testid="task-proposal-context">
                  <ReactMarkdown remarkPlugins={[remarkGfm]}>{spec.context}</ReactMarkdown>
                </div>
              )}
            </div>
          )}

          {criteria.length > 0 && (
            <div>
              <div className="font-semibold mb-0.5" style={{ color: 'var(--text-secondary)' }}>{tp('criteria')}</div>
              <ul className="list-disc pl-4 flex flex-col gap-0.5" style={{ color: 'var(--text-primary)' }}>
                {criteria.map((item, index) => <li key={index} className="leading-relaxed">{item}</li>)}
              </ul>
            </div>
          )}

          {md.assignee_nickname && (
            <div style={{ color: 'var(--text-secondary)' }} data-testid="task-proposal-assignee">
              <span className="font-semibold">{tp('assignee')}:</span>{' '}
              <span style={{ color: 'var(--accent-light)' }}>@{md.assignee_nickname}</span>
            </div>
          )}

          <div className="flex items-start gap-1.5" style={{ color: 'var(--text-muted)' }}>
            <GitBranch size={12} style={{ flexShrink: 0, marginTop: 1 }} />
            <span>{tp('branchNote')}</span>
          </div>
        </div>

        {status === 'approved' && (
          <div className="pl-7 flex flex-wrap items-center gap-2" data-testid="task-proposal-approved">
            {resolution.dispatch_error ? (
              <span className="flex items-center gap-1.5" style={{ color: '#fb923c' }}>
                <AlertTriangle size={13} /> {tp('approvedNotStarted', { code: resolution.dispatch_error })}
              </span>
            ) : (
              <span className="flex items-center gap-1.5" style={{ color: '#22c55e' }}>
                <CheckCircle size={13} /> {tp('approved')}
              </span>
            )}
            <button
              type="button"
              className="underline"
              style={{ color: 'var(--accent-light)' }}
              data-testid="task-proposal-open-board"
              onClick={() => window.dispatchEvent(new CustomEvent(OPEN_ROOM_TAB_EVENT, {
                detail: { tab: 'board', taskId: resolution.task_id || null },
              }))}
            >
              {tp('openBoard')}
            </button>
          </div>
        )}
        {status === 'rejected' && (
          <div className="pl-7 flex items-center gap-1.5" style={{ color: 'var(--text-muted)' }} data-testid="task-proposal-rejected">
            <XCircle size={13} /> {tp('rejected')}
          </div>
        )}
        {status === 'superseded' && (
          <div className="pl-7" style={{ color: 'var(--text-muted)' }} data-testid="task-proposal-superseded">
            {tp('superseded')}
          </div>
        )}

        {isPending && revisionSent && !revising && (
          <div className="pl-7" style={{ color: 'var(--text-secondary)' }} data-testid="task-proposal-revision-sent">
            {tp('revisionRequested')}
          </div>
        )}

        {isPending && revising && (
          <div className="pl-7 flex flex-col gap-2">
            <textarea
              value={revisionText}
              onChange={event => setRevisionText(event.target.value)}
              placeholder={tp('revisePlaceholder')}
              rows={3}
              maxLength={4000}
              autoFocus
              className="w-full rounded-lg px-2.5 py-1.5 text-xs outline-none resize-y"
              style={{ background: 'var(--bg-input, var(--bg-card))', border: '1px solid var(--border)', color: 'var(--text-primary)' }}
              data-testid="task-proposal-revision-input"
            />
            <div className="flex gap-2">
              <button
                type="button"
                onClick={doRevise}
                disabled={pending || !revisionText.trim()}
                className="px-3 py-1.5 rounded-lg font-semibold"
                style={btnStyle('rgba(20,184,166,0.15)', ACCENT, 'rgba(20,184,166,0.4)')}
                data-testid="task-proposal-revision-send"
              >
                {tp('send')}
              </button>
              <button
                type="button"
                onClick={() => { setRevising(false); setRevisionText(''); }}
                disabled={pending}
                className="px-3 py-1.5 rounded-lg"
                style={btnStyle('transparent', 'var(--text-secondary)', 'var(--border)')}
              >
                {tp('cancel')}
              </button>
            </div>
          </div>
        )}

        {error && (
          <div className="pl-7" style={{ color: '#f87171' }} data-testid="task-proposal-error">{error}</div>
        )}

        {isPending && !revising && (
          <div className="pl-7 flex flex-wrap gap-2">
            <button
              type="button"
              onClick={doApprove}
              disabled={pending}
              className="flex items-center gap-1.5 px-3 py-1.5 rounded-lg font-semibold"
              style={btnStyle('rgba(34,197,94,0.15)', '#22c55e', 'rgba(34,197,94,0.4)')}
              data-testid="task-proposal-approve"
            >
              <CheckCircle size={12} /> {tp('approve')}
            </button>
            <button
              type="button"
              onClick={() => { setRevising(true); setRevisionSent(false); }}
              disabled={pending}
              className="flex items-center gap-1.5 px-3 py-1.5 rounded-lg"
              style={btnStyle('rgba(20,184,166,0.1)', ACCENT, 'rgba(20,184,166,0.35)')}
              data-testid="task-proposal-revise"
            >
              <Pencil size={12} /> {tp('revise')}
            </button>
            <button
              type="button"
              onClick={doReject}
              disabled={pending}
              className="flex items-center gap-1.5 px-3 py-1.5 rounded-lg"
              style={btnStyle('transparent', 'var(--text-secondary)', 'var(--border)')}
              data-testid="task-proposal-reject"
            >
              <XCircle size={12} /> {tp('reject')}
            </button>
          </div>
        )}
      </div>
    </div>
  );
}
