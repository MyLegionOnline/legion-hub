import { useState } from 'react';
import { CheckCircle, GitCompare, Loader2, Trash2, Wrench } from 'lucide-react';
import { useGitState } from '../context/GitStateContext';

/* internal design notes E7 — the BRANCHES_REPAIRED card:
 * what "Repair branches" fixed, which merged branches may be deleted (one
 * button, the person's yes), and which branches need the divergence review. */

const API = import.meta.env.VITE_API_URL || '';

function label(b) {
  return b.title ? `${b.title} (${b.name})` : b.name;
}

function Section({ title, children, testId }) {
  return (
    <div className="flex flex-col gap-0.5" data-testid={testId}>
      <span className="text-[10px] font-medium" style={{ color: 'var(--text-secondary)' }}>{title}</span>
      <ul className="flex flex-col gap-0.5 pl-3 list-disc">{children}</ul>
    </div>
  );
}

export function BranchRepairCard({ msg, roomId, token, readOnly }) {
  const md = msg.metadata || {};
  const fixed = md.fixed || [];
  const candidates = md.cleanup?.candidates || [];
  const skipped = md.cleanup?.skipped || [];
  const needsReview = md.needs_review || [];
  const warnings = md.warnings || [];
  const { invalidate } = useGitState();

  const [cleanup, setCleanup] = useState(null); // {status, msg}

  const deleteMerged = async () => {
    if (cleanup?.status === 'pending' || candidates.length === 0) return;
    if (!window.confirm(
      `Delete ${candidates.length} merged branch(es)?\n\n` +
      candidates.map(b => `• ${label(b)} — in ${b.merged_into}`).join('\n') +
      '\n\nEach branch is checked again and backed up under refs/legion/trash/. The remote repository is not affected.'
    )) return;
    setCleanup({ status: 'pending' });
    try {
      const res = await fetch(`${API}/api/v1/rooms/${roomId}/git/cleanup`, {
        method: 'POST',
        headers: { Authorization: `Bearer ${token}`, 'Content-Type': 'application/json' },
        body: JSON.stringify({ dry_run: false, names: candidates.map(b => b.name) }),
      });
      const data = await res.json().catch(() => ({}));
      if (res.ok) {
        const kept = data.kept || [];
        setCleanup({
          status: data.ok ? 'done' : 'error',
          msg: `Deleted ${(data.deleted || []).length} branch(es)`
            + (kept.length ? `; kept: ${kept.map(k => `${k.name} (${k.reason})`).join(', ')}` : '')
            + '.' + (data.error ? ` ${data.error}` : ''),
        });
        invalidate?.();
      } else {
        setCleanup({ status: 'error', msg: String(data.detail || `HTTP ${res.status}`) });
      }
    } catch (err) {
      setCleanup({ status: 'error', msg: err.message || 'Error' });
    }
  };

  const nothing = fixed.length === 0 && candidates.length === 0 && needsReview.length === 0;

  return (
    <div className="flex justify-center my-2">
      <div
        data-testid="branch-repair-card"
        className="flex flex-col gap-2 rounded-2xl px-3 py-2.5 text-[10px] w-full max-w-[560px]"
        style={{ background: 'var(--bg-card)', border: '1px solid var(--border)', color: 'var(--text-muted)' }}
      >
        <div className="flex items-center gap-1.5" style={{ color: 'var(--text-primary)' }}>
          <Wrench size={12} style={{ color: '#06b6d4' }} />
          <span className="font-medium">{msg.content || 'Branch repair'}</span>
          <span className="ml-auto" style={{ opacity: 0.6 }}>{msg.time}</span>
        </div>

        {nothing && (
          <p className="flex items-center gap-1">
            <CheckCircle size={11} style={{ color: '#22c55e' }} />
            The branches match git: nothing to fix, delete or review.
          </p>
        )}

        {fixed.length > 0 && (
          <Section title="Fixed" testId="branch-repair-fixed">
            {fixed.map((f, i) => (
              <li key={`${f.what}-${f.id || i}`}>
                {f.title ? <span style={{ color: 'var(--text-secondary)' }}>{f.title}</span> : null}
                {f.name ? <code className="ml-1">{f.name}</code> : null}
                {' — '}{f.detail}
              </li>
            ))}
          </Section>
        )}

        {candidates.length > 0 && (
          <Section title="Merged — can be deleted" testId="branch-repair-candidates">
            {candidates.map(b => (
              <li key={b.name}>{label(b)} — in {b.merged_into}</li>
            ))}
          </Section>
        )}

        {skipped.length > 0 && (
          <Section title="Merged but kept">
            {skipped.map(b => <li key={b.name}>{label(b)} — {b.reason}</li>)}
          </Section>
        )}

        {needsReview.length > 0 && (
          <Section title="Needs your review" testId="branch-repair-review">
            {needsReview.map(b => (
              <li key={b.name}>
                <GitCompare size={9} className="inline mr-1" style={{ color: '#fbbf24' }} />
                {label(b)} — {b.reason}
              </li>
            ))}
          </Section>
        )}

        {warnings.length > 0 && (
          <p style={{ color: '#f97316' }}>{warnings.join(' ')}</p>
        )}

        {candidates.length > 0 && !readOnly && cleanup?.status !== 'done' && (
          <button
            data-testid="branch-repair-delete"
            onClick={deleteMerged}
            disabled={cleanup?.status === 'pending'}
            className="flex items-center gap-1 self-start px-2 py-1 rounded-lg"
            style={{ background: 'var(--bg-hover)', color: 'var(--text-primary)', opacity: cleanup?.status === 'pending' ? 0.6 : 1 }}
          >
            {cleanup?.status === 'pending' ? <Loader2 size={10} className="animate-spin" /> : <Trash2 size={10} />}
            Delete {candidates.length} merged branch(es)
          </button>
        )}
        {cleanup?.msg && (
          <p data-testid="branch-repair-cleanup-result" style={{ color: cleanup.status === 'error' ? '#f87171' : '#22c55e' }}>
            {cleanup.msg}
          </p>
        )}
      </div>
    </div>
  );
}
