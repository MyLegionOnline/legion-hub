/* Pipeline editor form (internal design notes E6, R14).
 *
 * Edits the spec JSON directly; the backend validator is the one judge
 * (POST /pipelines/validate while typing, and on save). Its errors
 * ("nodes[2].prompt: …") show under the matching field and in one list on top.
 * Every save is a new version; roles are bound with PUT /roles after it.
 */
import { useEffect, useMemo, useRef, useState } from 'react';
import { ArrowDown, ArrowUp, Plus, Trash2, AlertTriangle, CheckCircle, Loader2, X } from 'lucide-react';
import { pipelinesRequest, responseErrors } from '../api/pipelines';
import { pt } from '../lib/pipelinesI18n';
import {
  NODE_AGENT, NODE_APPROVAL, NODE_GROUP, MAX_GROUP_ITEMS, MAX_WHEN_CHARS, DEFAULT_SETTINGS, FIELD_TYPES, INPUT_FIELD_TYPES,
  emptySpec, newNode, changeNodeType, cleanSpec, renameKey, removeKey, renameRole,
  schemaToFields, fieldsToSchema, arraySources, availableRefs, whenRefs, whenProblem, errorsByPath, downstreamKeys,
} from '../lib/pipelineSpec';
import { PipelineGraph } from './PipelineGraph';
import { inputCls, inputStyle } from '../lib/pipelineUi';

const labelCls = 'block text-[11px] font-medium mb-1';
const labelStyle = { color: 'var(--text-secondary)' };
const TYPE_LABEL = { string: 'tString', number: 'tNumber', integer: 'tInteger', boolean: 'tBoolean', string_list: 'tStringList', list: 'tList', object: 'tObject' };

function FieldErrors({ errors, warning = false }) {
  if (!errors?.length) return null;
  return (
    <div className="mt-1 flex flex-col gap-0.5" data-testid={warning ? 'field-warning' : 'field-error'}>
      {errors.map((e, i) => <p key={i} className="text-[11px]" style={{ color: warning ? '#f59e0b' : '#f87171' }}>{e}</p>)}
    </div>
  );
}

/* "Run only when": a condition over the input and earlier outputs (no {{ }}). */
function WhenField({ node, spec, groupKey, set, errors, warnings }) {
  const value = node.when || '';
  const local = whenProblem(value);
  const refs = whenRefs(spec, node.key, groupKey);
  const bad = local || errors?.length;
  return (
    <div data-testid={`when-${node.key}`}>
      <label className={labelCls} style={labelStyle} htmlFor={`when-input-${groupKey || ''}-${node.key}`}>{pt('when')}</label>
      <input id={`when-input-${groupKey || ''}-${node.key}`} value={value} spellCheck={false}
        placeholder={pt('whenPlaceholder')} aria-label={pt('when')} maxLength={MAX_WHEN_CHARS + 50}
        className={`${inputCls} font-mono`} style={{ ...inputStyle, borderColor: bad ? '#f87171' : 'var(--border)' }}
        onChange={(ev) => set({ when: ev.target.value })} />
      <p className="text-[10px] mt-0.5" style={{ color: 'var(--text-muted)' }}>{pt('whenHint')}</p>
      {refs.length > 0 && (
        <div className="flex flex-wrap gap-1 mt-1 items-center">
          <span className="text-[10px]" style={{ color: 'var(--text-muted)' }}>{pt('whenRefsHint')}</span>
          {refs.map(r => (
            <button type="button" key={r} className="text-[10px] font-mono px-1.5 py-0.5 rounded"
              style={{ background: 'var(--bg-hover)', color: 'var(--text-secondary)' }}
              onClick={() => set({ when: r })}>{r}</button>
          ))}
        </div>
      )}
      <FieldErrors errors={[...(local ? [pt(local)] : []), ...(errors || [])]} />
      <FieldErrors errors={warnings} warning />
    </div>
  );
}

function Section({ title, hint, children, right }) {
  return (
    <section className="rounded-xl p-3 flex flex-col gap-2" style={{ background: 'var(--bg-panel)', border: '1px solid var(--border)' }}>
      <div className="flex items-center justify-between gap-2">
        <h3 className="text-xs font-semibold" style={{ color: 'var(--text-primary)' }}>{title}</h3>
        {right}
      </div>
      {hint && <p className="text-[11px] -mt-1" style={{ color: 'var(--text-muted)' }}>{hint}</p>}
      {children}
    </section>
  );
}

function SmallButton({ onClick, children, title, danger, disabled, testId }) {
  return (
    <button type="button" onClick={onClick} title={title} aria-label={title} disabled={disabled} data-testid={testId}
      className="flex items-center gap-1 text-[11px] px-2 py-1 rounded-lg"
      style={{ color: danger ? '#f87171' : 'var(--text-secondary)', background: 'var(--bg-hover)', opacity: disabled ? 0.5 : 1 }}>
      {children}
    </button>
  );
}

/* ------------------------------------------------------------------------ */
/* JSON-Schema builder: flat fields, or raw JSON                            */
/* ------------------------------------------------------------------------ */

export function SchemaEditor({ value, onChange, types = FIELD_TYPES, testId, errors }) {
  // Rows are local: a row whose name is still empty is not in the schema yet.
  const [fields, setRows] = useState(() => schemaToFields(value));
  const [json, setJson] = useState(() => schemaToFields(value) === null);
  const [text, setText] = useState(() => JSON.stringify(value ?? { type: 'object', properties: {} }, null, 2));
  const [parseError, setParseError] = useState(null);
  const lastSent = useRef(value);

  // Re-read rows and JSON text when the value changes from outside.
  useEffect(() => {
    if (value !== lastSent.current) {
      setText(JSON.stringify(value ?? { type: 'object', properties: {} }, null, 2));
      setRows(schemaToFields(value));
      setParseError(null);
    }
    lastSent.current = value;
  }, [value]);

  const emit = (schema) => { lastSent.current = schema; onChange(schema); };
  const setFields = (next) => {
    setRows(next);
    const schema = fieldsToSchema(next);
    setText(JSON.stringify(schema, null, 2));
    emit(schema);
  };
  const canForm = fields !== null;

  return (
    <div className="flex flex-col gap-1.5" data-testid={testId}>
      <div className="flex gap-1 self-end">
        <button type="button" disabled={!canForm} onClick={() => setJson(false)}
          className="text-[10px] px-2 py-0.5 rounded" title={canForm ? '' : pt('jsonOnly')}
          style={{ color: !json ? 'var(--accent)' : 'var(--text-muted)', background: !json ? 'var(--bg-hover)' : 'transparent', opacity: canForm ? 1 : 0.5 }}>
          {pt('formMode')}
        </button>
        <button type="button" onClick={() => setJson(true)} className="text-[10px] px-2 py-0.5 rounded"
          style={{ color: json ? 'var(--accent)' : 'var(--text-muted)', background: json ? 'var(--bg-hover)' : 'transparent' }}>
          {pt('jsonMode')}
        </button>
      </div>
      {json || !canForm ? (
        <>
          {!canForm && <p className="text-[10px]" style={{ color: 'var(--text-muted)' }}>{pt('jsonOnly')}</p>}
          <textarea value={text} rows={Math.min(14, Math.max(4, text.split('\n').length))}
            spellCheck={false} aria-label={pt('jsonMode')}
            className={`${inputCls} font-mono`} style={inputStyle}
            onChange={(e) => {
              setText(e.target.value);
              try {
                const parsed = JSON.parse(e.target.value);
                setParseError(null);
                setRows(schemaToFields(parsed));
                emit(parsed);
              } catch (err) {
                setParseError(err.message);
              }
            }} />
          {parseError && <p className="text-[11px]" style={{ color: '#f87171' }}>{pt('jsonInvalid', { error: parseError })}</p>}
        </>
      ) : (
        <div className="flex flex-col gap-1">
          {fields.map((f, i) => (
            <div key={i} className="flex gap-1.5 items-center" data-testid="schema-field">
              <input value={f.name} placeholder={pt('field')} aria-label={pt('field')}
                className={`${inputCls} font-mono`} style={{ ...inputStyle, maxWidth: 160 }}
                onChange={(e) => setFields(fields.map((x, j) => (j === i ? { ...x, name: e.target.value } : x)))} />
              <select value={f.type} aria-label={pt('fieldType')} className={inputCls} style={{ ...inputStyle, maxWidth: 130 }}
                onChange={(e) => setFields(fields.map((x, j) => (j === i ? { ...x, type: e.target.value } : x)))}>
                {types.map(t => <option key={t} value={t}>{pt(TYPE_LABEL[t])}</option>)}
              </select>
              <label className="flex items-center gap-1 text-[11px] whitespace-nowrap" style={labelStyle}>
                <input type="checkbox" checked={f.required}
                  onChange={(e) => setFields(fields.map((x, j) => (j === i ? { ...x, required: e.target.checked } : x)))} />
                {pt('required')}
              </label>
              <button type="button" aria-label={pt('remove')} title={pt('remove')} className="p-1"
                onClick={() => setFields(fields.filter((_, j) => j !== i))} style={{ color: 'var(--text-muted)' }}>
                <X size={12} />
              </button>
            </div>
          ))}
          <div>
            <SmallButton onClick={() => setFields([...fields, { name: '', type: 'string', required: true }])}>
              <Plus size={11} /> {pt('addField')}
            </SmallButton>
          </div>
        </div>
      )}
      <FieldErrors errors={errors} />
    </div>
  );
}

/* ------------------------------------------------------------------------ */
/* One step (agent / approval / group)                                       */
/* ------------------------------------------------------------------------ */

// Separate sides: React warns when `border` and `borderLeft` mix across renders.
function frame(color, left) {
  const side = `1px solid ${color}`;
  return { borderTop: side, borderRight: side, borderBottom: side, borderLeft: `3px solid ${left}` };
}

function KeyInput({ value, onCommit, error }) {
  const [draft, setDraft] = useState(value);
  useEffect(() => setDraft(value), [value]);
  return (
    <input value={draft} aria-label={pt('key')} placeholder={pt('keyHint')}
      className={`${inputCls} font-mono`} style={{ ...inputStyle, borderColor: error ? '#f87171' : 'var(--border)' }}
      onChange={(e) => setDraft(e.target.value.toLowerCase().replace(/[^a-z0-9_]/g, '_'))}
      onBlur={() => { if (draft && draft !== value) onCommit(draft); else setDraft(value); }} />
  );
}

function NodeCard({ node, path, spec, setSpec, updateNode, siblings, siblingNodes, groupKey, index, count, move, errs, warnMap = {} }) {
  const e = (field) => errs[`${path}.${field}`];
  const nodeErrors = errs[path];
  const set = (patch) => updateNode({ ...node, ...patch });
  const refs = node.type !== NODE_GROUP ? availableRefs(spec, node.key, groupKey) : [];
  // A step can depend only on steps that do not already depend on it.
  const below = downstreamKeys(siblingNodes, node.key);
  const otherSiblings = siblings.filter(k => k !== node.key && (!below.has(k) || (node.depends_on || []).includes(k)));
  const deps = node.depends_on || [];
  const roles = Object.keys(spec.roles || {});
  const typeColor = node.type === NODE_GROUP ? '#a78bfa' : node.type === NODE_APPROVAL ? '#f59e0b' : '#818cf8';

  return (
    <div className="rounded-xl p-3 flex flex-col gap-2" data-testid={`pipeline-node-${node.key}`}
      style={{ background: 'var(--bg-card)', ...frame(nodeErrors || Object.keys(errs).some(k => k.startsWith(`${path}.`) && !k.startsWith(`${path}.nodes[`)) ? 'rgba(248,113,113,0.6)' : 'var(--border)', typeColor) }}>
      <div className="flex items-center gap-2">
        <select value={node.type} aria-label={pt('type')} className={inputCls} style={{ ...inputStyle, maxWidth: 160 }}
          onChange={(ev) => updateNode(changeNodeType(spec, node, ev.target.value))}>
          <option value={NODE_AGENT}>{pt('typeAgent')}</option>
          <option value={NODE_APPROVAL}>{pt('typeApproval')}</option>
          {!groupKey && <option value={NODE_GROUP}>{pt('typeGroup')}</option>}
        </select>
        <div className="flex-1" style={{ maxWidth: 200 }}>
          <KeyInput value={node.key} error={e('key')}
            onCommit={(k) => setSpec(s => renameKey(s, node.key, k))} />
        </div>
        <div className="flex-1" />
        <SmallButton title={pt('moveUp')} disabled={index === 0} onClick={() => move(-1)}><ArrowUp size={11} /></SmallButton>
        <SmallButton title={pt('moveDown')} disabled={index === count - 1} onClick={() => move(1)}><ArrowDown size={11} /></SmallButton>
        <SmallButton title={pt('remove')} danger onClick={() => setSpec(s => removeKey(s, node.key))}><Trash2 size={11} /></SmallButton>
      </div>
      <FieldErrors errors={[...(nodeErrors || []), ...(e('key') || []), ...(e('type') || [])]} />

      <div>
        <label className={labelCls} style={labelStyle}>{pt('stepTitle')}</label>
        <input value={node.title || ''} className={inputCls} style={inputStyle} aria-label={pt('stepTitle')}
          onChange={(ev) => set({ title: ev.target.value })} />
        <FieldErrors errors={e('title')} />
      </div>

      {node.type === NODE_AGENT && (
        <div>
          <label className={labelCls} style={labelStyle}>{pt('role')}</label>
          <select value={node.role || ''} className={inputCls} style={inputStyle} aria-label={pt('role')}
            onChange={(ev) => set({ role: ev.target.value })}>
            <option value="">{pt('chooseRole')}</option>
            {roles.map(r => <option key={r} value={r}>{r}</option>)}
          </select>
          <FieldErrors errors={e('role')} />
        </div>
      )}

      {node.type === NODE_GROUP && (
        <div className="grid grid-cols-1 md:grid-cols-3 gap-2">
          <div className="md:col-span-2">
            <label className={labelCls} style={labelStyle}>{pt('forEach')}</label>
            <select value={node.for_each || ''} className={`${inputCls} font-mono`} style={inputStyle} aria-label={pt('forEach')}
              onChange={(ev) => set({ for_each: ev.target.value })}>
              <option value="">{pt('forEachNone')}</option>
              {[...new Set([...arraySources(spec, node.key), ...(node.for_each ? [node.for_each] : [])])].map(src => (
                <option key={src} value={src}>{src}</option>
              ))}
            </select>
            <p className="text-[10px] mt-0.5" style={{ color: 'var(--text-muted)' }}>{pt('forEachHint')}</p>
            <FieldErrors errors={e('for_each')} />
          </div>
          <div>
            <label className={labelCls} style={labelStyle}>{pt('maxItems')}</label>
            <input type="number" min={1} max={MAX_GROUP_ITEMS} value={node.max_items ?? MAX_GROUP_ITEMS}
              className={inputCls} style={inputStyle} aria-label={pt('maxItems')}
              onChange={(ev) => set({ max_items: ev.target.value === '' ? null : Number(ev.target.value) })} />
            <FieldErrors errors={e('max_items')} />
          </div>
          {(node.nodes || []).length > 1 && (
            <div>
              <label className={labelCls} style={labelStyle}>{pt('groupOutput')}</label>
              <select value={node.output || ''} className={`${inputCls} font-mono`} style={inputStyle} aria-label={pt('groupOutput')}
                onChange={(ev) => set({ output: ev.target.value || null })}>
                <option value="">{pt('groupOutputAuto')}</option>
                {(node.nodes || []).map(c => <option key={c.key} value={c.key}>{c.key}</option>)}
              </select>
              <FieldErrors errors={e('output')} />
            </div>
          )}
        </div>
      )}

      {node.type !== NODE_GROUP && (
        <div>
          <label className={labelCls} style={labelStyle}>{pt('prompt')}</label>
          <textarea value={node.prompt || ''} rows={4} className={inputCls} style={inputStyle} aria-label={pt('prompt')}
            onChange={(ev) => set({ prompt: ev.target.value })} />
          {refs.length > 0 && (
            <div className="flex flex-wrap gap-1 mt-1 items-center">
              <span className="text-[10px]" style={{ color: 'var(--text-muted)' }}>{pt('promptHint')}</span>
              {refs.map(r => (
                <button type="button" key={r} className="text-[10px] font-mono px-1.5 py-0.5 rounded"
                  style={{ background: 'var(--bg-hover)', color: 'var(--text-secondary)' }}
                  onClick={() => set({ prompt: `${node.prompt || ''}${r}` })}>{r}</button>
              ))}
            </div>
          )}
          <FieldErrors errors={e('prompt')} />
        </div>
      )}

      {otherSiblings.length > 0 && (
        <div>
          <label className={labelCls} style={labelStyle}>{pt('dependsOn')}</label>
          <div className="flex flex-wrap gap-1.5" role="group" aria-label={pt('dependsOn')}>
            {otherSiblings.map(k => {
              const on = deps.includes(k);
              return (
                <button type="button" key={k} aria-pressed={on}
                  onClick={() => set({ depends_on: on ? deps.filter(d => d !== k) : [...deps, k] })}
                  className="text-[11px] font-mono px-2 py-0.5 rounded-full"
                  style={{ border: `1px solid ${on ? 'var(--accent)' : 'var(--border)'}`, color: on ? 'var(--accent)' : 'var(--text-muted)', background: on ? 'rgba(99,102,241,0.1)' : 'transparent' }}>
                  {k}
                </button>
              );
            })}
          </div>
          <FieldErrors errors={e('depends_on')} />
          {!groupKey && deps.length > 1 && (
            <div className="mt-1.5 flex items-center gap-2">
              <span className="text-[11px]" style={labelStyle}>{pt('join')}</span>
              <select value={node.join || 'all'} className={inputCls} style={{ ...inputStyle, maxWidth: 220 }} aria-label={pt('join')}
                onChange={(ev) => set({ join: ev.target.value })}>
                <option value="all">{pt('joinAll')}</option>
                <option value="any_success">{pt('joinAny')}</option>
              </select>
              <FieldErrors errors={e('join')} />
            </div>
          )}
        </div>
      )}

      <WhenField node={node} spec={spec} groupKey={groupKey} set={set}
        errors={e('when')} warnings={warnMap[`${path}.when`]} />

      {node.type === NODE_AGENT && (
        <>
          <div>
            <div className="flex items-center justify-between">
              <label className={labelCls} style={labelStyle}>{pt('outputSchema')}</label>
              {node.output_schema
                ? <SmallButton onClick={() => set({ output_schema: null })}>{pt('removeOutput')}</SmallButton>
                : <SmallButton testId="add-output" onClick={() => set({ output_schema: { type: 'object', properties: {} } })}><Plus size={11} /> {pt('addOutput')}</SmallButton>}
            </div>
            {node.output_schema ? (
              <>
                <p className="text-[10px] mb-1" style={{ color: 'var(--text-muted)' }}>{pt('outputHint')}</p>
                <SchemaEditor value={node.output_schema} onChange={(schema) => set({ output_schema: schema })}
                  errors={e('output_schema')} testId={`output-schema-${node.key}`} />
              </>
            ) : <p className="text-[11px]" style={{ color: 'var(--text-muted)' }}>{pt('noOutput')}</p>}
          </div>
          <div className="grid grid-cols-2 gap-2">
            <div>
              <label className={labelCls} style={labelStyle}>{pt('retries')}</label>
              <input type="number" min={0} max={5} value={node.retries ?? 0} className={inputCls} style={inputStyle} aria-label={pt('retries')}
                onChange={(ev) => set({ retries: ev.target.value === '' ? 0 : Number(ev.target.value) })} />
              <FieldErrors errors={e('retries')} />
            </div>
            <div>
              <label className={labelCls} style={labelStyle}>{pt('timeout')}</label>
              <input type="number" min={1} value={node.timeout_min ?? ''} className={inputCls} style={inputStyle} aria-label={pt('timeout')}
                onChange={(ev) => set({ timeout_min: ev.target.value === '' ? null : Number(ev.target.value) })} />
              <FieldErrors errors={e('timeout_min')} />
            </div>
          </div>
        </>
      )}

      {node.type === NODE_APPROVAL && (
        <div className="grid grid-cols-2 gap-2">
          <div>
            <label className={labelCls} style={labelStyle}>{pt('approvalTimeout')}</label>
            <input type="number" min={1} value={node.timeout_min ?? ''} className={inputCls} style={inputStyle} aria-label={pt('approvalTimeout')}
              onChange={(ev) => {
                const v = ev.target.value === '' ? null : Number(ev.target.value);
                set({ timeout_min: v, on_timeout: v == null ? null : (node.on_timeout || 'continue') });
              }} />
            <FieldErrors errors={e('timeout_min')} />
          </div>
          {node.timeout_min != null && (
            <div>
              <label className={labelCls} style={labelStyle}>{pt('onTimeout')}</label>
              <select value={node.on_timeout || 'continue'} className={inputCls} style={inputStyle} aria-label={pt('onTimeout')}
                onChange={(ev) => set({ on_timeout: ev.target.value })}>
                <option value="continue">{pt('onTimeoutContinue')}</option>
                <option value="cancel">{pt('onTimeoutCancel')}</option>
              </select>
              <FieldErrors errors={e('on_timeout')} />
            </div>
          )}
        </div>
      )}

      {node.type === NODE_GROUP && (
        <div className="flex flex-col gap-2 pl-3" style={{ borderLeft: '1px dashed var(--border)' }}>
          <FieldErrors errors={e('nodes')} />
          {(node.nodes || []).map((child, j) => (
            <NodeCard key={`${j}-${child.key}`} node={child} path={`${path}.nodes[${j}]`} spec={spec} setSpec={setSpec}
              groupKey={node.key} index={j} count={(node.nodes || []).length} errs={errs} warnMap={warnMap}
              siblings={(node.nodes || []).map(c => c.key)} siblingNodes={node.nodes || []}
              move={(dir) => {
                const kids = [...(node.nodes || [])];
                const [it] = kids.splice(j, 1);
                kids.splice(j + dir, 0, it);
                set({ nodes: kids });
              }}
              updateNode={(next) => set({ nodes: (node.nodes || []).map((c, k) => (k === j ? next : c)) })} />
          ))}
          <div>
            <SmallButton onClick={() => {
              const kids = node.nodes || [];
              const child = newNode(spec, NODE_AGENT, { inGroup: true });
              if (kids.length) child.depends_on = [kids[kids.length - 1].key];
              set({ nodes: [...kids, child] });
            }}><Plus size={11} /> {pt('addChildStep')}</SmallButton>
          </div>
        </div>
      )}
    </div>
  );
}

/* ------------------------------------------------------------------------ */
/* The editor                                                                */
/* ------------------------------------------------------------------------ */

export function PipelineEditor({ room, token, agents, pipeline, onSaved, onClose }) {
  const isNew = !pipeline?.id;
  const [name, setName] = useState(pipeline?.name || '');
  const [description, setDescription] = useState(pipeline?.description || '');
  const [spec, setSpec] = useState(() => pipeline?.spec ? structuredClone(pipeline.spec) : emptySpec());
  const [roleAgents, setRoleAgents] = useState(() => ({ ...(pipeline?.roles || {}) }));
  const [check, setCheck] = useState({ errors: [], warnings: [], ok: null, checking: false });
  const [saving, setSaving] = useState(false);
  const [saveError, setSaveError] = useState(null);
  const [dirty, setDirty] = useState(false);
  const firstRender = useRef(true);

  const errs = useMemo(() => errorsByPath(check.errors), [check.errors]);
  const warns = check.warnings;
  const warnMap = useMemo(() => errorsByPath(check.warnings), [check.warnings]);
  const cleaned = useMemo(() => cleanSpec(spec), [spec]);

  // Validate while typing (debounced); the server's answer is the truth.
  useEffect(() => {
    if (firstRender.current) { firstRender.current = false; if (isNew) return undefined; }
    let alive = true;
    setCheck(c => ({ ...c, checking: true }));
    const timer = setTimeout(async () => {
      const res = await pipelinesRequest(token, `/${room.id}/pipelines/validate`, { method: 'POST', body: { spec: cleaned } });
      if (!alive) return;
      if (res.ok) {
        setCheck({ errors: res.data.errors || [], warnings: res.data.warnings || [], ok: res.data.ok, checking: false });
        // A failed save's message is stale once the spec changed.
        setSaveError(null);
      } else setCheck({ errors: responseErrors(res).errors, warnings: [], ok: null, checking: false });
    }, 700);
    return () => { alive = false; clearTimeout(timer); };
  }, [cleaned, room.id, token, isNew]);

  const edit = (fn) => { setDirty(true); setSpec(fn); };
  const updateTop = (i) => (next) => edit(s => ({ ...s, nodes: s.nodes.map((n, j) => (j === i ? next : n)) }));
  const moveTop = (i) => (dir) => edit(s => {
    const nodes = [...s.nodes];
    const [it] = nodes.splice(i, 1);
    nodes.splice(i + dir, 0, it);
    return { ...s, nodes };
  });
  const settings = { ...DEFAULT_SETTINGS, ...(spec.settings || {}) };
  const setSetting = (k, v) => edit(s => ({ ...s, settings: { ...DEFAULT_SETTINGS, ...(s.settings || {}), [k]: v } }));
  const inputFields = schemaToFields(spec.input_schema);
  const roomAgents = (agents || []).filter(a => !a.is_master);
  const topKeys = (spec.nodes || []).map(n => n.key);

  const save = async () => {
    if (saving) return;
    setSaving(true); setSaveError(null);
    const roles = {};
    for (const r of Object.keys(spec.roles || {})) roles[r] = roleAgents[r] || null;
    let res;
    if (isNew) {
      res = await pipelinesRequest(token, `/${room.id}/pipelines`, { method: 'POST', body: { name: name.trim(), description, spec: cleaned, roles } });
    } else {
      res = await pipelinesRequest(token, `/${room.id}/pipelines/${pipeline.id}`, { method: 'PATCH', body: { name: name.trim(), description, spec: cleaned } });
      if (res.ok) {
        const rr = await pipelinesRequest(token, `/${room.id}/pipelines/${pipeline.id}/roles`, { method: 'PUT', body: roles });
        if (rr.ok) res.data.roles = rr.data;
        else res = rr;
      }
    }
    setSaving(false);
    if (res.ok) {
      setDirty(false);
      onSaved?.(res.data);
      return;
    }
    const info = responseErrors(res);
    setSaveError(info.message);
    if (info.errors.length) setCheck({ errors: info.errors, warnings: info.warnings, ok: false, checking: false });
  };

  const close = () => {
    if (dirty && !window.confirm(pt('discardConfirm'))) return;
    onClose?.();
  };

  const roleEntries = Object.entries(spec.roles || {});

  return (
    <div className="flex flex-col h-full min-h-0" data-testid="pipeline-editor">
      <div className="flex-shrink-0 flex items-center gap-2 px-4 py-2.5 border-b" style={{ borderColor: 'var(--border)' }}>
        <button type="button" onClick={close} className="text-xs px-2 py-1 rounded-lg" style={{ color: 'var(--text-secondary)', background: 'var(--bg-hover)' }}>
          {pt('back')}
        </button>
        <h2 className="text-sm font-semibold flex-1 truncate" style={{ color: 'var(--text-primary)' }}>
          {isNew ? pt('newPipeline') : name || pipeline.name}
          {!isNew && <span className="ml-2 text-[11px] font-normal" style={{ color: 'var(--text-muted)' }}>{pt('version', { n: pipeline.current_version })}</span>}
        </h2>
        {dirty && <span className="text-[11px]" style={{ color: 'var(--text-muted)' }}>{pt('unsaved')}</span>}
        {check.checking
          ? <Loader2 size={13} className="animate-spin" style={{ color: 'var(--text-muted)' }} />
          : check.ok ? <CheckCircle size={13} style={{ color: '#22c55e' }} aria-label={pt('specOk')} /> : null}
        <button type="button" onClick={save} disabled={saving || !name.trim()}
          className="text-xs px-3 py-1.5 rounded-lg font-medium"
          style={{ background: 'var(--accent)', color: '#fff', opacity: saving || !name.trim() ? 0.6 : 1 }}>
          {saving ? pt('saving') : pt('save')}
        </button>
      </div>

      <div className="flex-1 min-h-0 flex">
        <div className="flex-1 min-w-0 overflow-y-auto p-4 flex flex-col gap-3">
          {(check.errors.length > 0 || saveError) && (
            <div className="rounded-xl p-3 text-xs" data-testid="pipeline-errors"
              style={{ background: 'rgba(239,68,68,0.07)', border: '1px solid rgba(239,68,68,0.35)' }}>
              <p className="font-semibold mb-1" style={{ color: '#f87171' }}>{saveError && !check.errors.length ? saveError : pt('errorsTitle')}</p>
              <ul className="list-disc pl-4 flex flex-col gap-0.5">
                {check.errors.map((er, i) => <li key={i} className="font-mono text-[11px]" style={{ color: 'var(--text-secondary)' }}>{er}</li>)}
              </ul>
            </div>
          )}
          {warns.length > 0 && (
            <div className="rounded-xl p-3 text-xs" data-testid="pipeline-warnings"
              style={{ background: 'rgba(245,158,11,0.07)', border: '1px solid rgba(245,158,11,0.35)' }}>
              <p className="font-semibold mb-1 flex items-center gap-1" style={{ color: '#f59e0b' }}><AlertTriangle size={12} /> {pt('warningsTitle')}</p>
              <ul className="list-disc pl-4 flex flex-col gap-0.5">
                {warns.map((w, i) => <li key={i} className="font-mono text-[11px]" style={{ color: 'var(--text-secondary)' }}>{w}</li>)}
              </ul>
            </div>
          )}

          <Section title={pt('name')}>
            <input value={name} onChange={(e) => { setDirty(true); setName(e.target.value); }} placeholder={pt('namePlaceholder')}
              aria-label={pt('name')} className={inputCls} style={inputStyle} maxLength={120} />
            <textarea value={description} onChange={(e) => { setDirty(true); setDescription(e.target.value); }} rows={2}
              placeholder={pt('description')} aria-label={pt('description')} className={inputCls} style={inputStyle} />
          </Section>

          <Section title={pt('roles')} hint={pt('rolesHint')}>
            {roleEntries.map(([rk, rv]) => (
              <div key={rk} className="flex gap-1.5 items-center" data-testid={`pipeline-role-${rk}`}>
                <RoleKeyInput value={rk} onCommit={(nk) => {
                  if (!nk || nk === rk || spec.roles[nk]) return;
                  edit(s => renameRole(s, rk, nk));
                  setRoleAgents(m => { const out = { ...m, [nk]: m[rk] }; delete out[rk]; return out; });
                }} />
                <input value={rv?.description || ''} placeholder={pt('roleDescription')} aria-label={pt('roleDescription')}
                  className={inputCls} style={inputStyle}
                  onChange={(e) => edit(s => ({ ...s, roles: { ...s.roles, [rk]: { ...(s.roles[rk] || {}), description: e.target.value } } }))} />
                <select value={roleAgents[rk] || ''} aria-label={`${pt('role')} ${rk}`} className={inputCls} style={{ ...inputStyle, maxWidth: 200 }}
                  onChange={(e) => { setDirty(true); setRoleAgents(m => ({ ...m, [rk]: e.target.value || null })); }}>
                  <option value="">{pt('unbound')}</option>
                  {roomAgents.map(a => <option key={a.id} value={a.id}>{a.name}</option>)}
                  {roleAgents[rk] && !roomAgents.some(a => a.id === roleAgents[rk]) && (
                    <option value={roleAgents[rk]}>{pt('notInRoom')}</option>
                  )}
                </select>
                <button type="button" aria-label={pt('remove')} title={pt('remove')} className="p-1" style={{ color: 'var(--text-muted)' }}
                  onClick={() => edit(s => { const roles = { ...s.roles }; delete roles[rk]; return { ...s, roles }; })}>
                  <X size={12} />
                </button>
                <FieldErrors errors={errs[`roles.${rk}`]} />
              </div>
            ))}
            <FieldErrors errors={errs.roles} />
            <div>
              <SmallButton onClick={() => edit(s => {
                let k = 'role'; let i = 2;
                while (s.roles?.[k]) { k = `role_${i}`; i += 1; }
                return { ...s, roles: { ...(s.roles || {}), [k]: { description: '' } } };
              })}><Plus size={11} /> {pt('addRole')}</SmallButton>
            </div>
          </Section>

          <Section title={pt('input')} hint={pt('inputHint')}>
            <SchemaEditor value={spec.input_schema} types={inputFields === null ? FIELD_TYPES : INPUT_FIELD_TYPES}
              onChange={(schema) => edit(s => ({ ...s, input_schema: schema }))} errors={errs.input_schema} testId="input-schema" />
          </Section>

          <Section title={pt('steps')} hint={pt('stepsHint')}>
            <FieldErrors errors={errs.nodes} />
            {(spec.nodes || []).map((node, i) => (
              <NodeCard key={`${i}-${node.key}`} node={node} path={`nodes[${i}]`} spec={spec} setSpec={edit}
                updateNode={updateTop(i)} siblings={topKeys} siblingNodes={spec.nodes || []} groupKey={null} index={i} count={topKeys.length}
                move={moveTop(i)} errs={errs} warnMap={warnMap} />
            ))}
            <div className="flex flex-wrap gap-1.5">
              <SmallButton testId="add-step" onClick={() => edit(s => ({ ...s, nodes: [...(s.nodes || []), newNode(s, NODE_AGENT)] }))}>
                <Plus size={11} /> {pt('addStep')}
              </SmallButton>
              <SmallButton testId="add-group" onClick={() => edit(s => {
                const g = newNode(s, NODE_GROUP);
                const last = (s.nodes || []).at(-1);
                if (last) g.depends_on = [last.key];
                return { ...s, nodes: [...(s.nodes || []), g] };
              })}><Plus size={11} /> {pt('addGroup')}</SmallButton>
              <SmallButton testId="add-approval" onClick={() => edit(s => {
                const a = newNode(s, NODE_APPROVAL);
                const last = (s.nodes || []).at(-1);
                if (last) a.depends_on = [last.key];
                return { ...s, nodes: [...(s.nodes || []), a] };
              })}><Plus size={11} /> {pt('addApproval')}</SmallButton>
            </div>
          </Section>

          <Section title={pt('settings')}>
            <label className="flex items-center gap-2 text-xs" style={labelStyle}>
              <input type="checkbox" checked={!!settings.final_review} onChange={(e) => setSetting('final_review', e.target.checked)} />
              {pt('finalReview')}
            </label>
            <label className="flex items-center gap-2 text-xs" style={labelStyle}>
              <input type="checkbox" checked={!!settings.release_queue_while_waiting}
                onChange={(e) => setSetting('release_queue_while_waiting', e.target.checked)} />
              {pt('releaseQueue')}
            </label>
            <div className="grid grid-cols-2 gap-2">
              <div>
                <label className={labelCls} style={labelStyle}>{pt('runTimeout')}</label>
                <input type="number" min={1} value={settings.run_timeout_min ?? ''} className={inputCls} style={inputStyle} aria-label={pt('runTimeout')}
                  onChange={(e) => setSetting('run_timeout_min', e.target.value === '' ? null : Number(e.target.value))} />
                <FieldErrors errors={errs['settings.run_timeout_min']} />
              </div>
              <div>
                <label className={labelCls} style={labelStyle}>{pt('inputsLimit')}</label>
                <input type="number" min={1000} max={200000} step={1000} value={settings.inputs_token_limit ?? 30000}
                  className={inputCls} style={inputStyle} aria-label={pt('inputsLimit')}
                  onChange={(e) => setSetting('inputs_token_limit', Number(e.target.value))} />
                <FieldErrors errors={errs['settings.inputs_token_limit']} />
              </div>
            </div>
          </Section>
        </div>

        <aside className="hidden lg:flex flex-col w-80 flex-shrink-0 border-l overflow-auto p-3 gap-2" style={{ borderColor: 'var(--border)' }}>
          <h3 className="text-xs font-semibold" style={{ color: 'var(--text-primary)' }}>{pt('graph')}</h3>
          <PipelineGraph spec={spec} onSelect={(k) => document.querySelector(`[data-testid="pipeline-node-${k}"]`)?.scrollIntoView({ behavior: 'smooth', block: 'center' })} />
        </aside>
      </div>
    </div>
  );
}

function RoleKeyInput({ value, onCommit }) {
  const [draft, setDraft] = useState(value);
  useEffect(() => setDraft(value), [value]);
  return (
    <input value={draft} aria-label={pt('roleKey')} placeholder={pt('roleKey')}
      className={`${inputCls} font-mono`} style={{ ...inputStyle, maxWidth: 140 }}
      onChange={(e) => setDraft(e.target.value.toLowerCase().replace(/[^a-z0-9_]/g, '_'))}
      onBlur={() => { if (draft !== value) onCommit(draft); }} />
  );
}
