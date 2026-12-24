import { useEffect, useMemo, useState } from 'react';
import { Server, CheckCircle, XCircle, Clock } from 'lucide-react';
import {
  tm, schemaFields, initialFormValues, formContent, elicitationOutcome, secondsLeft,
} from '../lib/mcpAccess';

const ACCENT = '#818cf8';
const TONE = { ok: '#22c55e', warn: '#f97316', muted: 'var(--text-muted)' };

function userIdFromToken(token) {
  try { return JSON.parse(atob(String(token).split('.')[1])).sub; } catch { return null; }
}

const inputStyle = {
  background: 'var(--bg-input)', border: '1px solid var(--border)', color: 'var(--text-primary)', outline: 'none',
};

function Field({ field, value, error, disabled, onChange }) {
  const id = `mcp-field-${field.name}`;
  const label = (
    <label htmlFor={id} className="text-[11px] font-medium" style={{ color: 'var(--text-primary)' }}>
      {field.title}
      {field.required && <span className="ml-1 text-[10px]" style={{ color: 'var(--text-muted)' }}>({tm('required')})</span>}
    </label>
  );
  let control;
  if (field.kind === 'boolean') {
    control = (
      <label className="flex items-center gap-2 text-[11px] cursor-pointer" style={{ color: 'var(--text-primary)' }}>
        <input id={id} type="checkbox" checked={!!value} disabled={disabled} onChange={e => onChange(e.target.checked)} data-testid={id} />
        {field.title}
      </label>
    );
  } else if (field.kind === 'enum') {
    const index = field.options.findIndex(option => option.value === value);
    control = (
      <select
        id={id} disabled={disabled} value={index < 0 ? '' : String(index)} data-testid={id}
        onChange={e => onChange(e.target.value === '' ? null : field.options[Number(e.target.value)].value)}
        className="px-2 py-1.5 rounded-lg text-[11px]" style={inputStyle}
      >
        <option value="">{tm('selectPlaceholder')}</option>
        {field.options.map((option, i) => <option key={i} value={String(i)}>{option.label}</option>)}
      </select>
    );
  } else if (field.kind === 'multi_enum') {
    const chosen = Array.isArray(value) ? value : [];
    control = (
      <div className="flex flex-wrap gap-2" data-testid={id}>
        {field.options.map((option, i) => (
          <label key={i} className="flex items-center gap-1 text-[11px] cursor-pointer" style={{ color: 'var(--text-primary)' }}>
            <input
              type="checkbox" disabled={disabled} checked={chosen.includes(option.value)}
              onChange={e => onChange(e.target.checked ? [...chosen, option.value] : chosen.filter(v => v !== option.value))}
            />
            {option.label}
          </label>
        ))}
      </div>
    );
  } else {
    const numeric = field.kind === 'number' || field.kind === 'integer';
    const type = numeric ? 'text' : field.format === 'email' ? 'email' : field.format === 'uri' ? 'url' : field.format === 'date' ? 'date' : 'text';
    control = (
      <input
        id={id} type={type} inputMode={numeric ? 'decimal' : undefined} disabled={disabled} value={value ?? ''}
        onChange={e => onChange(e.target.value)} data-testid={id}
        className="px-2 py-1.5 rounded-lg text-[11px]" style={{ ...inputStyle, borderColor: error ? '#f87171' : 'var(--border)' }}
      />
    );
  }
  return (
    <div className="flex flex-col gap-1">
      {field.kind !== 'boolean' && label}
      {control}
      {field.description && <span className="text-[10px] leading-snug" style={{ color: 'var(--text-muted)' }}>{field.description}</span>}
      {error && <span className="text-[10px]" style={{ color: '#f87171' }}>{error}</span>}
    </div>
  );
}

/**
 * Card of an MCP server's question during a call (`MCP_ELICITATION`,
 * internal design notes E5): a form built from
 * `requestedSchema`, then Accept / Decline. The outcome comes from the
 * MCP_ACCESS_DECISION event that closes the card (`mcp_access_resolution`).
 */
export function McpElicitationCard({ msg, token, roomId }) {
  const md = msg.metadata || {};
  const rawSchema = md.requestedSchema;
  const schema = useMemo(() => rawSchema || { type: 'object', properties: {} }, [rawSchema]);
  const fields = useMemo(() => schemaFields(schema), [schema]);
  const [values, setValues] = useState(() => initialFormValues(schema));
  const [errors, setErrors] = useState({});
  const [pending, setPending] = useState(false);
  const [error, setError] = useState(null);
  const [sent, setSent] = useState(null); // 'accept' | 'decline' | 'closed'
  const [now, setNow] = useState(() => Date.now());

  const resolution = md.mcp_access_resolution || null;
  const outcome = elicitationOutcome(resolution, userIdFromToken(token));
  const left = secondsLeft(msg.postedAt, md.timeout_seconds, now);
  // Closed only by events (or our own answer): a skewed clock must not hide
  // a question the Hub still waits for; its timeout closes the card itself.
  const open = !resolution && !sent;

  useEffect(() => {
    if (!open) return undefined;
    const id = setInterval(() => setNow(Date.now()), 1000);
    return () => clearInterval(id);
  }, [open]);

  const answer = async (action) => {
    if (!open || pending) return;
    let content;
    if (action === 'accept') {
      const checked = formContent(schema, values);
      setErrors(checked.errors);
      if (Object.keys(checked.errors).length) return;
      content = checked.content;
    }
    setPending(true); setError(null);
    try {
      const apiBase = import.meta.env.VITE_API_URL || '';
      const option = action === 'accept' ? 'Accept' : 'Decline';
      const response = await fetch(`${apiBase}/api/v1/rooms/${roomId}/questions/${md.question_id}/answer`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', Authorization: `Bearer ${token}` },
        body: JSON.stringify({ selected_options: [option], free_text: null, ...(content ? { content } : {}) }),
      });
      if (response.ok) setSent(action);
      else if (response.status === 404) setSent('closed');
      else {
        const data = await response.json().catch(() => ({}));
        setError(typeof data.detail === 'string' ? data.detail : tm('httpError', { status: response.status }));
      }
    } catch {
      setError(tm('networkError'));
    } finally { setPending(false); }
  };

  const answerSummary = resolution?.answer && Object.keys(resolution.answer).length
    ? Object.entries(resolution.answer).map(([k, v]) => `${k}: ${Array.isArray(v) ? v.join(', ') : String(v)}`).join(' · ')
    : null;

  return (
    <div className="flex justify-center my-3" data-testid="mcp-elicitation-card">
      <div className="flex flex-col gap-3 px-4 py-3 rounded-xl text-xs max-w-md w-full"
        style={{ background: 'rgba(99,102,241,0.07)', border: `1px solid ${open ? 'rgba(99,102,241,0.35)' : 'var(--border)'}` }}>
        <div className="flex items-start gap-2.5">
          <Server size={14} style={{ color: ACCENT, flexShrink: 0, marginTop: 1 }} />
          <div className="flex-1 min-w-0">
            <span className="font-semibold" style={{ color: ACCENT }}>{tm('cardHeading')}</span>
            <p className="text-[10px] mt-0.5" style={{ color: 'var(--text-muted)' }}>
              {tm('cardSubheading', { server: `'${md.server || 'MCP'}'`, tool: `'${md.tool || '?'}'` })}
              {md.mode && <> · {tm('modeNote', { mode: tm(`mode_${md.mode}`) })}</>}
            </p>
            {md.message && (
              <p className="mt-1.5 leading-snug whitespace-pre-wrap" style={{ color: 'var(--text-primary)' }} data-testid="mcp-elicitation-message">{md.message}</p>
            )}
          </div>
          <div className="flex flex-col items-end gap-1 flex-shrink-0">
            <span style={{ color: 'var(--text-muted)' }}>{msg.time}</span>
            {open && left !== null && left > 0 && (
              <span className="flex items-center gap-0.5 text-[10px]" style={{ color: left < 60 ? '#f87171' : 'var(--text-muted)' }}>
                <Clock size={9} />{Math.floor(left / 60)}:{String(left % 60).padStart(2, '0')}
              </span>
            )}
          </div>
        </div>

        {open ? (
          <div className="pl-6 flex flex-col gap-2.5">
            {fields.length
              ? fields.map(field => (
                <Field
                  key={field.name} field={field} value={values[field.name]} error={errors[field.name]} disabled={pending}
                  onChange={value => setValues(current => ({ ...current, [field.name]: value }))}
                />
              ))
              : <span className="text-[10px]" style={{ color: 'var(--text-muted)' }}>{tm('noFields')}</span>}
            <div className="flex gap-1.5">
              <button
                type="button" disabled={pending} onClick={() => answer('accept')} data-testid="mcp-elicitation-accept"
                className="flex items-center gap-1 px-3 py-1.5 rounded-lg text-[11px] font-medium"
                style={{ background: 'rgba(34,197,94,0.15)', color: '#22c55e', border: '1px solid rgba(34,197,94,0.4)', opacity: pending ? 0.6 : 1 }}
              >
                <CheckCircle size={11} />{tm('accept')}
              </button>
              <button
                type="button" disabled={pending} onClick={() => answer('decline')} data-testid="mcp-elicitation-decline"
                className="flex items-center gap-1 px-3 py-1.5 rounded-lg text-[11px] font-medium"
                style={{ background: 'transparent', color: 'var(--text-secondary)', border: '1px solid var(--border)', opacity: pending ? 0.6 : 1 }}
              >
                <XCircle size={11} />{tm('decline')}
              </button>
            </div>
            {error && <span className="text-[11px]" style={{ color: '#f87171' }} data-testid="mcp-elicitation-error">{error}</span>}
          </div>
        ) : (
          <div className="pl-6 flex flex-col gap-1" data-testid="mcp-elicitation-status">
            {outcome ? (
              <span className="text-[11px]" style={{ color: TONE[outcome.tone] }}>{outcome.text}</span>
            ) : sent === 'accept' || sent === 'decline' ? (
              <span className="text-[11px]" style={{ color: 'var(--text-secondary)' }}>{tm('sent')}</span>
            ) : sent === 'closed' ? (
              <span className="text-[11px]" style={{ color: 'var(--text-muted)' }}>{tm('closed')}</span>
            ) : (
              <span className="text-[11px]" style={{ color: 'var(--text-muted)' }}>{tm('expired')}</span>
            )}
            {answerSummary && (
              <span className="text-[10px]" style={{ color: 'var(--text-muted)' }}>{tm('yourAnswer')}: {answerSummary}</span>
            )}
          </div>
        )}
      </div>
    </div>
  );
}
