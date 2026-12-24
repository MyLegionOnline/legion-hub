/* Fields that webhooks (internal design notes E9) and chain triggers
 * (internal design notes E4) share: the filter
 * (path, operator, value; all must hold) and the map from paths of the
 * payload or the finished run to the fields of the run input.
 */
import { X } from 'lucide-react';
import { pt } from '../lib/pipelinesI18n';
import { inputCls, inputStyle } from '../lib/pipelineUi';

const OPS = ['eq', 'in', 'exists', 'regex'];

const labelCls = 'block text-[11px] font-medium mb-1';
const smallCls = 'text-[10px] px-2 py-0.5 rounded-full';

export function FilterRows({ rows, setRows, hint, pathPlaceholder = 'action', testId = 'pipeline-webhook-filter' }) {
  const set = (i, patch) => setRows(all => all.map((r, j) => (j === i ? { ...r, ...patch } : r)));
  return (
    <div>
      <p className={labelCls} style={{ color: 'var(--text-secondary)' }}>{pt('webhookFilters')}</p>
      {hint && <p className="text-[10px] mb-1" style={{ color: 'var(--text-muted)' }}>{hint}</p>}
      {rows.map((r, i) => (
        <div key={i} className="flex gap-1 mb-1" data-testid={testId}>
          <input aria-label={pt('webhookFilterPath')} value={r.path} onChange={e => set(i, { path: e.target.value })}
            placeholder={pathPlaceholder} className={`${inputCls} font-mono`} style={inputStyle} maxLength={200} />
          <select aria-label={pt('webhookFilterOp')} value={r.op} onChange={e => set(i, { op: e.target.value })}
            className="rounded-lg px-1 text-xs" style={inputStyle}>
            {OPS.map(op => <option key={op} value={op}>{pt(`webhookOp_${op}`)}</option>)}
          </select>
          {r.op === 'exists' ? (
            <select aria-label={pt('webhookFilterValue')} value={r.value} onChange={e => set(i, { value: e.target.value })}
              className={inputCls} style={inputStyle}>
              <option value="true">{pt('webhookExistsYes')}</option>
              <option value="false">{pt('webhookExistsNo')}</option>
            </select>
          ) : (
            <input aria-label={pt('webhookFilterValue')} value={r.value} onChange={e => set(i, { value: e.target.value })}
              placeholder={r.op === 'in' ? 'opened, reopened' : r.op === 'regex' ? '^feat' : 'opened'}
              className={`${inputCls} font-mono`} style={inputStyle} maxLength={500} />
          )}
          <button type="button" aria-label={pt('remove')} onClick={() => setRows(all => all.filter((_, j) => j !== i))}
            style={{ color: 'var(--text-muted)' }}><X size={12} /></button>
        </div>
      ))}
      <button type="button" className={smallCls} style={{ border: '1px solid var(--border)', color: 'var(--text-secondary)' }}
        onClick={() => setRows(all => [...all, { path: '', op: 'eq', value: '' }])}>
        + {pt('webhookAddFilter')}
      </button>
    </div>
  );
}

/** Input field ← path rows; *fields* (the input schema's) feed a datalist. */
export function InputMapRows({ rows, setRows, fields, label, pathLabel, pathPlaceholder, listId, testId = 'pipeline-webhook-map' }) {
  const set = (i, patch) => setRows(all => all.map((r, j) => (j === i ? { ...r, ...patch } : r)));
  return (
    <div>
      <p className={labelCls} style={{ color: 'var(--text-secondary)' }}>{label}</p>
      {rows.map((r, i) => (
        <div key={i} className="flex gap-1 mb-1 items-center" data-testid={testId}>
          <input aria-label={pt('webhookMapField')} value={r.field} onChange={e => set(i, { field: e.target.value })}
            list={listId} placeholder={fields[0] || 'field'} className={`${inputCls} font-mono`} style={inputStyle} maxLength={64} />
          <span className="text-[11px]" style={{ color: 'var(--text-muted)' }}>←</span>
          <input aria-label={pathLabel} value={r.path} onChange={e => set(i, { path: e.target.value })}
            placeholder={pathPlaceholder} className={`${inputCls} font-mono`} style={inputStyle} maxLength={200} />
          <button type="button" aria-label={pt('remove')} onClick={() => setRows(all => all.filter((_, j) => j !== i))}
            style={{ color: 'var(--text-muted)' }}><X size={12} /></button>
        </div>
      ))}
      <datalist id={listId}>{fields.map(f => <option key={f} value={f} />)}</datalist>
      <button type="button" className={smallCls} style={{ border: '1px solid var(--border)', color: 'var(--text-secondary)' }}
        onClick={() => setRows(all => [...all, { field: '', path: '' }])}>
        + {pt('webhookAddMap')}
      </button>
    </div>
  );
}
