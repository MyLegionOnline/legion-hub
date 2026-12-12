// Pure helpers for the Pipelines tab editor (internal design notes E6).
//
// The editor edits the spec itself (the JSON the backend validates), so a spec
// saved by ChatMaster or imported from a file round-trips without loss. The
// backend validator (POST /pipelines/validate) stays the only judge; these
// helpers only shape the form.

export const NODE_AGENT = 'agent';
export const NODE_APPROVAL = 'approval';
export const NODE_GROUP = 'group';
export const MAX_GROUP_ITEMS = 20;
export const KEY_RE = /^[a-z][a-z0-9_]{0,39}$/;
export const MAX_WHEN_CHARS = 500;
// A node whose `when` was false: done, no work, transparent to dependents.
export const NOT_TAKEN = 'not_taken';

export const DEFAULT_SETTINGS = {
  final_review: true,
  run_timeout_min: 480,
  max_cost_usd: null,
  inputs_token_limit: 30000,
  release_queue_while_waiting: false,
};

const ALLOWED = {
  [NODE_AGENT]: ['key', 'type', 'title', 'depends_on', 'join', 'when', 'role', 'prompt', 'output_schema', 'retries', 'timeout_min'],
  [NODE_APPROVAL]: ['key', 'type', 'title', 'depends_on', 'join', 'when', 'prompt', 'timeout_min', 'on_timeout'],
  [NODE_GROUP]: ['key', 'type', 'title', 'depends_on', 'join', 'when', 'for_each', 'max_items', 'nodes', 'output'],
};

export function emptySpec() {
  return {
    input_schema: { type: 'object', properties: {} },
    roles: { worker: { description: '' } },
    settings: { ...DEFAULT_SETTINGS },
    nodes: [],
  };
}

/** Every key used in the spec (top nodes and group children). */
export function allKeys(spec) {
  const out = [];
  for (const n of spec?.nodes || []) {
    if (n?.key) out.push(n.key);
    if (n?.type === NODE_GROUP) for (const c of n.nodes || []) if (c?.key) out.push(c.key);
  }
  return out;
}

export function uniqueKey(spec, base) {
  const taken = new Set(allKeys(spec));
  if (!taken.has(base)) return base;
  for (let i = 2; i < 1000; i += 1) if (!taken.has(`${base}_${i}`)) return `${base}_${i}`;
  return `${base}_${Date.now()}`;
}

export function newNode(spec, type, { inGroup = false } = {}) {
  const firstRole = Object.keys(spec?.roles || {})[0] || '';
  if (type === NODE_GROUP) {
    const key = uniqueKey(spec, 'group');
    const child = { key: uniqueKey({ nodes: [...(spec.nodes || []), { key }] }, 'step'), type: NODE_AGENT, role: firstRole, prompt: '', depends_on: [], retries: 0 };
    return { key, type: NODE_GROUP, for_each: '', max_items: MAX_GROUP_ITEMS, depends_on: [], nodes: [child] };
  }
  if (type === NODE_APPROVAL) {
    return { key: uniqueKey(spec, 'approve'), type: NODE_APPROVAL, prompt: '', depends_on: [] };
  }
  const prev = inGroup ? [] : (spec?.nodes || []);
  const last = prev.length ? prev[prev.length - 1].key : null;
  return {
    key: uniqueKey(spec, 'step'), type: NODE_AGENT, role: firstRole, prompt: '',
    depends_on: last ? [last] : [], retries: 0,
  };
}

/** Change a node's type, dropping fields the new type does not allow. */
export function changeNodeType(spec, node, type) {
  const base = newNode(spec, type);
  const kept = { ...base, key: node.key, title: node.title, depends_on: node.depends_on || [], when: node.when };
  if (node.prompt && type !== NODE_GROUP) kept.prompt = node.prompt;
  const out = {};
  for (const k of ALLOWED[type]) if (kept[k] !== undefined) out[k] = kept[k];
  return out;
}

/** Drop empty optional fields so the saved spec stays tidy. */
export function cleanSpec(spec) {
  const cleanNode = (n) => {
    const out = {};
    for (const [k, v] of Object.entries(n)) {
      if (v === '' && k !== 'prompt' && k !== 'for_each') continue;
      if (v === null || v === undefined) continue;
      if (k === 'when' && typeof v === 'string' && !v.trim()) continue; // empty = no condition
      if (k === 'depends_on' && Array.isArray(v) && v.length === 0) continue;
      if (k === 'join' && v === 'all') continue;
      if (k === 'nodes' && n.type === NODE_GROUP) { out.nodes = v.map(cleanNode); continue; }
      out[k] = v;
    }
    return out;
  };
  const settings = { ...(spec.settings || {}) };
  if (settings.run_timeout_min === '' || Number.isNaN(settings.run_timeout_min)) settings.run_timeout_min = null;
  return {
    ...spec,
    settings,
    nodes: (spec.nodes || []).map(cleanNode),
  };
}

/** *when* with references to node *oldKey* pointed at *newKey*. */
export function renameInWhen(when, oldKey, newKey) {
  if (typeof when !== 'string') return when;
  const re = new RegExp(`(^|[^\\w.])nodes\\.${oldKey}(?![\\w])`, 'g');
  return when.replace(re, `$1nodes.${newKey}`);
}

/** Rename a node key; update depends_on, conditions and group output pointing at it. */
export function renameKey(spec, oldKey, newKey) {
  const fix = (deps) => (deps || []).map(d => (d === oldKey ? newKey : d));
  const fixWhen = (o) => (o.when ? { ...o, when: renameInWhen(o.when, oldKey, newKey) } : o);
  return {
    ...spec,
    nodes: (spec.nodes || []).map(n => {
      const out = fixWhen({ ...n, key: n.key === oldKey ? newKey : n.key, depends_on: fix(n.depends_on) });
      if (n.type === NODE_GROUP) {
        out.nodes = (n.nodes || []).map(c => fixWhen({ ...c, key: c.key === oldKey ? newKey : c.key, depends_on: fix(c.depends_on) }));
        if (n.output === oldKey) out.output = newKey;
        if (typeof n.for_each === 'string' && n.for_each.startsWith(`nodes.${oldKey}.`)) {
          out.for_each = `nodes.${newKey}.${n.for_each.slice(`nodes.${oldKey}.`.length)}`;
        }
      }
      return out;
    }),
  };
}

/** Remove a node and every depends_on edge to it. */
export function removeKey(spec, key) {
  const fix = (deps) => (deps || []).filter(d => d !== key);
  return {
    ...spec,
    nodes: (spec.nodes || []).filter(n => n.key !== key).map(n => {
      const out = { ...n, depends_on: fix(n.depends_on) };
      if (n.type === NODE_GROUP) {
        out.nodes = (n.nodes || []).filter(c => c.key !== key).map(c => ({ ...c, depends_on: fix(c.depends_on) }));
        if (n.output === key) delete out.output;
      }
      return out;
    }),
  };
}

export function renameRole(spec, oldKey, newKey) {
  const roles = {};
  for (const [k, v] of Object.entries(spec.roles || {})) roles[k === oldKey ? newKey : k] = v;
  const fix = (n) => (n.role === oldKey ? { ...n, role: newKey } : n);
  return {
    ...spec,
    roles,
    nodes: (spec.nodes || []).map(n => (n.type === NODE_GROUP ? { ...n, nodes: (n.nodes || []).map(fix) } : fix(n))),
  };
}

// ---------------------------------------------------------------------------
// Simple JSON-Schema builder (object of flat fields)
// ---------------------------------------------------------------------------

export const FIELD_TYPES = ['string', 'number', 'integer', 'boolean', 'string_list', 'list', 'object'];
export const INPUT_FIELD_TYPES = ['string', 'number', 'integer', 'boolean', 'string_list'];

function fieldType(schema) {
  if (!schema || typeof schema !== 'object') return null;
  const extra = Object.keys(schema).filter(k => !['type', 'items', 'description'].includes(k));
  if (extra.length) return null;
  const t = schema.type;
  if (['string', 'number', 'integer', 'boolean'].includes(t) && !schema.items) return t;
  if (t === 'object' && !schema.items) return 'object';
  if (t === 'array') {
    if (!schema.items) return 'list';
    const it = schema.items;
    if (it && typeof it === 'object' && Object.keys(it).length === 1 && it.type === 'string') return 'string_list';
    return null;
  }
  return null;
}

/** Fields of an object schema, or null when the form cannot show it. */
export function schemaToFields(schema) {
  if (schema == null) return [];
  if (typeof schema !== 'object' || schema.type !== 'object') return null;
  const extra = Object.keys(schema).filter(k => !['type', 'properties', 'required', 'description'].includes(k));
  if (extra.length) return null;
  const required = new Set(Array.isArray(schema.required) ? schema.required : []);
  const fields = [];
  for (const [name, sub] of Object.entries(schema.properties || {})) {
    const type = fieldType(sub);
    if (!type) return null;
    fields.push({ name, type, required: required.has(name), description: sub.description || '' });
  }
  return fields;
}

export function fieldsToSchema(fields) {
  const properties = {};
  const required = [];
  for (const f of fields) {
    const name = (f.name || '').trim();
    if (!name) continue;
    let sub;
    if (f.type === 'string_list') sub = { type: 'array', items: { type: 'string' } };
    else if (f.type === 'list') sub = { type: 'array' };
    else sub = { type: f.type };
    if (f.description) sub.description = f.description;
    properties[name] = sub;
    if (f.required) required.push(name);
  }
  const out = { type: 'object', properties };
  if (required.length) out.required = required;
  return out;
}

// ---------------------------------------------------------------------------
// References and list sources
// ---------------------------------------------------------------------------

function arrayProps(schema) {
  const out = [];
  for (const [name, sub] of Object.entries(schema?.properties || {})) {
    if (sub && (sub.type === 'array' || (Array.isArray(sub.type) && sub.type.includes('array')))) out.push(name);
  }
  return out;
}

function upstream(deps, key) {
  const seen = new Set();
  const stack = [...(deps[key] || [])];
  while (stack.length) {
    const k = stack.pop();
    if (seen.has(k)) continue;
    seen.add(k);
    stack.push(...(deps[k] || []));
  }
  return seen;
}

function topDeps(spec) {
  const deps = {};
  for (const n of spec?.nodes || []) deps[n.key] = n.depends_on || [];
  return deps;
}

/** Keys of *nodes* that depend on *key*, directly or through others. */
export function downstreamKeys(nodes, key) {
  const deps = {};
  for (const n of nodes || []) deps[n.key] = n.depends_on || [];
  return new Set(Object.keys(deps).filter(k => k !== key && upstream(deps, k).has(key)));
}

/** Lists a group can iterate: input arrays and array fields of other top agent steps. */
export function arraySources(spec, groupKey) {
  const out = arrayProps(spec?.input_schema).map(f => `input.${f}`);
  for (const n of spec?.nodes || []) {
    if (n.key === groupKey || n.type !== NODE_AGENT || !n.output_schema) continue;
    for (const f of arrayProps(n.output_schema)) out.push(`nodes.${n.key}.output.${f}`);
  }
  return out;
}

/** References a prompt of node *key* (inside *groupKey*, if any) can use. */
export function availableRefs(spec, key, groupKey = null) {
  const refs = [];
  for (const f of Object.keys(spec?.input_schema?.properties || {})) refs.push(`{{input.${f}}}`);
  const deps = topDeps(spec);
  const top = Object.fromEntries((spec?.nodes || []).map(n => [n.key, n]));
  const anc = upstream(deps, groupKey || key);
  if (groupKey) {
    refs.push('{{item}}', '{{item_index}}');
    const group = top[groupKey];
    const cdeps = {};
    for (const c of group?.nodes || []) cdeps[c.key] = c.depends_on || [];
    for (const s of upstream(cdeps, key)) {
      const c = (group.nodes || []).find(x => x.key === s);
      if (c?.type === NODE_AGENT && c.output_schema) refs.push(`{{nodes.${s}.output}}`);
    }
  }
  for (const k of anc) {
    const n = top[k];
    if (!n) continue;
    if (n.type === NODE_AGENT && n.output_schema) {
      const props = Object.keys(n.output_schema.properties || {});
      if (props.length) for (const p of props) refs.push(`{{nodes.${k}.output.${p}}}`);
      else refs.push(`{{nodes.${k}.output}}`);
    } else if (n.type === NODE_GROUP) {
      refs.push(`{{nodes.${k}}}`, `{{count(nodes.${k})}}`);
    }
  }
  return refs;
}

/** References a `when` of node *key* can use: the prompt's, without braces. */
export function whenRefs(spec, key, groupKey = null) {
  return availableRefs(spec, key, groupKey).map(r => r.slice(2, -2));
}

/**
 * The light client check of a `when` (the backend validator judges the rest):
 * null when fine or empty (= no condition), else a message key of pipelinesI18n.
 */
export function whenProblem(when) {
  if (typeof when !== 'string' || !when.trim()) return null;
  if (when.includes('{{') || when.includes('}}')) return 'whenNoBraces';
  if (when.length > MAX_WHEN_CHARS) return 'whenTooLong';
  return null;
}

/** [{node: 'repair' | 'group.child', when}] — every conditional step of *spec*. */
export function specConditions(spec) {
  const out = [];
  for (const n of spec?.nodes || []) {
    if (n?.when) out.push({ node: n.key, when: n.when });
    if (n?.type === NODE_GROUP) for (const c of n.nodes || []) if (c?.when) out.push({ node: `${n.key}.${c.key}`, when: c.when });
  }
  return out;
}

// ---------------------------------------------------------------------------
// Validator errors → fields
// ---------------------------------------------------------------------------

/** Split "nodes[2].prompt: unknown reference" into a path → messages map. */
export function errorsByPath(lines) {
  const map = {};
  for (const line of lines || []) {
    const m = /^([A-Za-z_][\w.[\]-]*): (.*)$/s.exec(line);
    const path = m ? m[1] : '';
    const msg = m ? m[2] : line;
    (map[path] = map[path] || []).push(msg);
  }
  return map;
}

// ---------------------------------------------------------------------------
// Read-only graph layout
// ---------------------------------------------------------------------------

/** Top-level nodes in rows by depth: [{key, type, row, col, deps}]. */
export function graphLayout(spec) {
  const nodes = (spec?.nodes || []).filter(n => n && n.key);
  const keys = new Set(nodes.map(n => n.key));
  const depth = {};
  const visiting = new Set();
  const byKey = Object.fromEntries(nodes.map(n => [n.key, n]));
  const level = (k) => {
    if (depth[k] != null) return depth[k];
    if (visiting.has(k)) return 0; // a cycle: the validator reports it
    visiting.add(k);
    const deps = (byKey[k].depends_on || []).filter(d => keys.has(d) && d !== k);
    depth[k] = deps.length ? Math.max(...deps.map(level)) + 1 : 0;
    visiting.delete(k);
    return depth[k];
  };
  const rows = {};
  const out = [];
  for (const n of nodes) {
    const row = level(n.key);
    const col = rows[row] || 0;
    rows[row] = col + 1;
    out.push({ key: n.key, type: n.type, node: n, row, col, deps: (n.depends_on || []).filter(d => keys.has(d)) });
  }
  return out;
}

/** A task closed because its `when` was false (a group child's copy). */
export function taskNotTaken(task) {
  return task?.stop_reason === NOT_TAKEN && task?.state === 'completed';
}

/**
 * Aggregate task states per top-level node key (a group's children roll up into it).
 * *runNodes* (the run's `nodes`: key → {status}) adds the steps that never got a
 * task: a top-level step whose `when` was false is `not_taken`.
 */
export function nodeStatesFromTasks(spec, tasks, runNodes = null) {
  const parent = {};
  for (const n of spec?.nodes || []) {
    parent[n.key] = n.key;
    if (n.type === NODE_GROUP) for (const c of n.nodes || []) parent[c.key] = n.key;
  }
  const out = {};
  for (const t of tasks || []) {
    if (t.state === 'continued') continue;
    const k = parent[t.node_key] || t.node_key;
    if (!k) continue;
    (out[k] = out[k] || []).push(taskNotTaken(t) ? NOT_TAKEN : t.state);
  }
  const summary = {};
  for (const [k, info] of Object.entries(runNodes || {})) {
    if (info?.status === NOT_TAKEN && !out[k]) summary[k] = NOT_TAKEN;
  }
  for (const [k, all] of Object.entries(out)) {
    // Not taken copies count as done next to taken ones; all not taken = not taken.
    const states = all.some(s => s !== NOT_TAKEN) ? all.map(s => (s === NOT_TAKEN ? 'completed' : s)) : null;
    if (!states) { summary[k] = NOT_TAKEN; continue; }
    if (states.some(s => s === 'failed')) summary[k] = 'failed';
    else if (states.some(s => ['in_progress', 'assigned', 'waiting_review', 'draft'].includes(s))) summary[k] = 'running';
    else if (states.some(s => s === 'blocked')) summary[k] = 'blocked';
    else if (states.every(s => ['completed', 'approved'].includes(s))) summary[k] = 'completed';
    else if (states.every(s => ['skipped', 'cancelled', 'rejected'].includes(s))) summary[k] = 'skipped';
    else summary[k] = 'running';
  }
  return summary;
}

// ---------------------------------------------------------------------------
// Run input form
// ---------------------------------------------------------------------------

/** Form fields for an input schema: [{name, type, required}] — type 'json' when the form cannot. */
export function inputFormFields(schema) {
  const required = new Set(schema?.required || []);
  return Object.entries(schema?.properties || {}).map(([name, sub]) => ({
    name, required: required.has(name), description: sub?.description || '',
    type: fieldType(sub) && fieldType(sub) !== 'list' && fieldType(sub) !== 'object' ? fieldType(sub) : 'json',
  }));
}

/** Text values for the form from a previous run's input (R22: Run again). */
export function inputToForm(fields, input) {
  const out = {};
  for (const f of fields) {
    const v = input?.[f.name];
    if (v === undefined || v === null) { out[f.name] = f.type === 'boolean' ? false : ''; continue; }
    if (f.type === 'boolean') out[f.name] = Boolean(v);
    else if (f.type === 'string_list') out[f.name] = Array.isArray(v) ? v.join('\n') : String(v);
    else if (f.type === 'json') out[f.name] = JSON.stringify(v, null, 2);
    else out[f.name] = String(v);
  }
  return out;
}

/** Build the run input; returns {input, errors: {field: message}}. */
export function formToInput(fields, values) {
  const input = {};
  const errors = {};
  for (const f of fields) {
    const raw = values[f.name];
    if (f.type === 'boolean') { input[f.name] = Boolean(raw); continue; }
    const text = typeof raw === 'string' ? raw : '';
    if (!text.trim()) continue;
    if (f.type === 'string') input[f.name] = text;
    else if (f.type === 'number' || f.type === 'integer') {
      const n = Number(text);
      if (Number.isNaN(n) || (f.type === 'integer' && !Number.isInteger(n))) errors[f.name] = f.type;
      else input[f.name] = n;
    } else if (f.type === 'string_list') {
      input[f.name] = text.split('\n').map(s => s.trim()).filter(Boolean);
    } else {
      try { input[f.name] = JSON.parse(text); } catch (e) { errors[f.name] = e.message; }
    }
  }
  return { input, errors };
}

export function formatDuration(seconds) {
  if (seconds == null || Number.isNaN(seconds)) return null;
  const s = Math.max(0, Math.round(seconds));
  if (s < 60) return `${s} s`;
  const m = Math.floor(s / 60);
  if (m < 60) return `${m} min ${s % 60} s`;
  const h = Math.floor(m / 60);
  return `${h} h ${m % 60} min`;
}

export function formatCost(usd) {
  if (usd == null) return null;
  if (usd === 0) return '$0';
  return usd < 0.01 ? `$${usd.toFixed(4)}` : `$${usd.toFixed(2)}`;
}

export function runDurationSeconds(run) {
  if (!run?.started_at) return null;
  const end = run.finished_at ? new Date(run.finished_at) : new Date();
  return (end - new Date(run.started_at)) / 1000;
}
